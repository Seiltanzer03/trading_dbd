"""Current position review from source-checked facts when action pricing is blocked."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import time

import httpx

from .ai_api import provider_error, reconciliation_response, success_body
from .ai_provider_explanation import _provider_headers, _sanitize_explanation
from .ai_provider_transport import post_json
from .ai_review_jobs import assert_review_deadline, provider_transport_timeout
from .reference_market_series import number, validate_reference_series


_REASONS = {
    'STALE_DATA': 'Опционная цепочка исключена из расчёта из-за просрочки или непроверенного времени.',
    'INPUTS_UNAVAILABLE': 'У обученных моделей отсутствуют актуальные входные данные.',
    'PRICE_UNAVAILABLE': 'Нет свежей подтверждённой котировки инструмента.',
    'SNAPSHOT_UPDATING': 'Полный расчёт действий обновляется в фоне. Ниже приведены доступные данные позиции.',
    'MARKET_CHANGED': 'Котировка изменилась или потеряла актуальность при расчёте действий.',
    'BROKER_RECONCILIATION_REQUIRED': 'Предыдущее действие ожидает сверки. Фактический объём и уровни у брокера пока неизвестны.',
}
logger = logging.getLogger(__name__)


def _clock(stamp):
    if stamp is None:
        return 'время неизвестно'
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).strftime('%d.%m.%Y %H:%M:%S UTC')
    except (ValueError, OverflowError, OSError):
        return 'время неизвестно'


def _reference(engine, instrument, now):
    series = getattr(engine.market, 'family_reference_series', None)
    if validate_reference_series(series, instrument, now, runtime=True) is not None:
        return None
    bars = series['bars']
    movements = {}
    for count in (3, 12):
        if len(bars) > count and bars[-1]['bar_end_ts'] - bars[-1-count]['bar_end_ts'] == count * 300:
            movements[str(count * 5)] = (bars[-1]['close'] / bars[-1-count]['close'] - 1) * 100
    last_hour = bars[-12:]
    bounds = None
    if len(last_hour) == 12 and last_hour[-1]['bar_end_ts'] - last_hour[0]['bar_end_ts'] == 3300:
        bounds = (min(bar['low'] for bar in last_hour), max(bar['high'] for bar in last_hour))
    return {'ticker': series['ticker'], 'observed_ts': series['observed_ts'],
            'received_ts': series['received_ts'], 'moves_pct': movements, 'hour_range': bounds}


def _observations(engine, trade, now):
    code = trade['instrument']
    position = engine.position.read_state(trade)
    try:
        tick = engine.canonical_tick_payload(copy_payload=False)
    except RuntimeError as exc:
        if str(exc) not in {'CANONICAL_LIVE_TICK_UNAVAILABLE', 'CANONICAL_LIVE_TICK_TRADE_MISMATCH'}:
            raise
        tick = {}
    raw = ((tick.get('feeds') or {}).get('price') or {}) if tick.get('instrument') == code else {}
    stamp = number(raw.get('ts') or raw.get('timestamp'))
    price = number(raw.get('value'))
    source = str(raw.get('source') or '')
    age = now - stamp if stamp is not None else None
    # Sources with explicit non-authority stay indicative even if just received.
    authoritative = (price is not None and price > 0 and stamp is not None
                     and 0 <= age <= 30 and bool(source)
                     and raw.get('status') in {'live', 'delayed'}
                     and raw.get('production_authority') is not False
                     and not source.startswith(('Bybit ', 'yfinance ')))
    entry, original_stop = number(trade.get('entry')), number(trade.get('stop'))
    stop, take = number(position.get('active_stop_price')), number(position.get('take'))
    exposure = number(position.get('remaining_position_fraction'))
    realized = number(position.get('realized_r_weighted'))
    current_r = to_stop = to_take = marked_r = None
    if authoritative and entry is not None and original_stop is not None and entry != original_stop:
        unit = entry - original_stop
        current_r = (price - entry) / unit
        to_stop = current_r - (stop - entry) / unit if stop is not None else None
        to_take = (take - entry) / unit - current_r if take is not None else None
        if exposure is not None and realized is not None:
            marked_r = realized + exposure * current_r
    return {
        'instrument': code, 'direction': trade['direction'], 'entry': entry,
        'stop': stop, 'take': take, 'exposure': exposure, 'realized_r': realized,
        'unpriced_fills': position.get('unpriced_fill_count'),
        'fill_basis': position.get('realized_price_basis'),
        'price': price, 'price_source': source, 'price_ts': stamp,
        'price_current': authoritative, 'current_r': current_r,
        'to_stop_r': to_stop, 'to_take_r': to_take, 'marked_r': marked_r,
        'reference': _reference(engine, code, now),
    }


def _risk_notes(facts):
    notes = {}
    stop, take = facts['to_stop_r'], facts['to_take_r']
    if (stop is not None and stop <= 0) or (take is not None and take <= 0):
        notes['barrier'] = 'Котировка пересекла уровень стопа или цели. Исполнение подтверждается отдельно у брокера.'
    elif stop is not None and take is not None:
        notes['risk'] = ('До стопа меньше расстояние, чем до цели.'
                         if stop < take else 'Расстояние до цели не превышает расстояния до стопа.')
    if not facts['price_current']:
        notes['price'] = 'Без свежей подтверждённой цены нельзя оценить текущий R и расстояния по позиции.'
    if facts['unpriced_fills']:
        notes['fills'] = 'В журнале есть фиксации без цены. Итог всей сделки остаётся неизвестным.'
    reference = facts['reference']
    if reference and reference['moves_pct']:
        moves = reference['moves_pct']
        if '15' in moves and '60' in moves and moves['15'] * moves['60'] < 0:
            notes['market'] = 'Движение за 15 и 60 минут разнонаправленное по закрытым свечам.'
        elif moves.get('15'):
            aligned = (moves['15'] > 0) == (facts['direction'] in {'long', 'buy'})
            notes['market'] = ('Последнее движение по закрытым свечам совпадает с направлением позиции.'
                               if aligned else 'Последнее движение по закрытым свечам направлено против позиции.')
    notes['model'] = 'Сравнение Expected и CVaR недоступно без подтверждённых входов для общего расчёта.'
    return notes


def _explain(notes):
    """Request bounded commentary over the independent, locally verified facts."""
    key = os.environ.get('OPENROUTER_API_KEY', '').strip()
    if not key:
        raise RuntimeError('OPENROUTER_API_KEY не настроен на сервере')
    model = os.environ.get('OPENROUTER_MODEL', 'openai/gpt-4o-mini')
    body = {
        'model': model, 'temperature': 0, 'max_tokens': 330,
        'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': (
                'Объясни по-русски, как указанные наблюдения вместе влияют на оценку риска. '
                'Выдели главное противоречие или ограничение в одном коротком абзаце. '
                'Опирайся исключительно на указанные наблюдения. Не указывай новых чисел, '
                'вероятностей, торговых команд или оценок направления будущей цены. '
                'Верни JSON {"interpretation":"текст","evidence":["ключ", ...]}. '
                'В evidence перечисли использованные ключи из входа.')},
            {'role': 'user', 'content': json.dumps(notes, ensure_ascii=False)},
        ],
    }
    assert_review_deadline()
    try:
        response = post_json('https://openrouter.ai/api/v1/chat/completions', body=body,
                             proxy=os.environ.get('OPENROUTER_PROXY', '').strip() or None,
                             headers=_provider_headers(key), timeout=provider_transport_timeout())
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f'OpenRouter HTTP {exc.response.status_code}') from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f'OpenRouter connection failed: {type(exc).__name__}') from exc
    try:
        result = response.json()
        payload = json.loads(result['choices'][0]['message']['content'])
        evidence = payload['evidence']
        explanation = _sanitize_explanation(payload['interpretation'])
        if (not isinstance(evidence, list) or not evidence
                or any(key not in notes for key in evidence)
                or not 20 <= len(explanation) <= 800
                or any(ch.isdigit() for ch in explanation)):
            raise ValueError('invalid contextual analysis')
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise RuntimeError('provider_bad_response: invalid contextual analysis') from exc
    return explanation, model


def _render(facts, notes, explanation, block, now):
    def fmt(val, spec='.2f'):
        return format(val, spec) if val is not None else 'н/д'

    direction = {'long': 'лонг', 'short': 'шорт'}.get(facts['direction'], facts['direction'])
    remaining = fmt(facts['exposure'], '.0%')
    pending = block['mode'] == 'BROKER_RECONCILIATION_REQUIRED'
    volume_label = 'Остаток по журналу от первоначального объёма' if pending else 'Остаток от первоначального объёма'
    fill_basis = {
        'user_supplied_broker_fill': 'Цены исполнений внесены пользователем.',
        'estimate_or_unspecified': 'В журнале есть оценочные цены исполнений.',
    }.get(facts['fill_basis'])
    lines = [
        'РАЗБОР ПОЗИЦИИ · НОВАЯ ТОРГОВАЯ КОМАНДА НЕ ВЫДАНА',
        f'{facts["instrument"]} · {direction} · снимок {_clock(now)}',
        '',
        'ПОЗИЦИЯ',
        f'{volume_label} {remaining}. '
        f'Вход {fmt(facts["entry"])} · стоп {fmt(facts["stop"])} · цель {fmt(facts["take"])}.',
        f'Зафиксировано по журналу {fmt(facts["realized_r"], "+.3f")} R до издержек.',
        *([fill_basis] if fill_basis else []),
        '',
        'КОТИРОВКА И РИСК',
        f'{"Текущая" if facts["price_current"] else "Последняя доступная"} цена '
        f'{fmt(facts["price"])} · {facts["price_source"] or "источник недоступен"} · {_clock(facts["price_ts"])}.',
    ]
    if facts['current_r'] is not None:
        if pending:
            lines.append(f'Движение от входа {fmt(facts["current_r"], "+.3f")} R. '
                         f'По уровням журнала до стопа {fmt(facts["to_stop_r"], "+.3f")} R '
                         f'и до цели {fmt(facts["to_take_r"], "+.3f")} R.')
        else:
            lines.extend([
                f'Открытая часть {fmt(facts["current_r"], "+.3f")} R · '
                f'до стопа {fmt(facts["to_stop_r"], "+.3f")} R · до цели {fmt(facts["to_take_r"], "+.3f")} R.',
                f'Оценка всей позиции по котировке {fmt(facts["marked_r"], "+.3f")} R до издержек.',
            ])
    reference = facts['reference']
    if reference:
        lines.extend(['', f'ЗАКРЫТЫЕ СВЕЧИ · {reference["ticker"]}',
                      f'Последняя свеча закрылась {_clock(reference["observed_ts"])}. '
                      f'Серия получена {_clock(reference["received_ts"])}.'])
        if reference['moves_pct']:
            lines.append(' · '.join(f'{minutes} мин {move:+.2f}%' for minutes, move in reference['moves_pct'].items()))
        if reference['hour_range']:
            low, high = reference['hour_range']
            lines.append(f'Диапазон котировок за час {low:.2f}–{high:.2f}.')
    lines.extend(['', 'ОСНОВНЫЕ НАБЛЮДЕНИЯ', *(f'• {note}' for note in notes.values()),
                  '', 'ДАННЫЕ И ОГРАНИЧЕНИЯ', _REASONS[block['mode']]])
    if block.get('age_sec') is not None:
        lines.append(f'Возраст последней цепочки {block["age_sec"] / 60:.0f} мин.')
    if explanation:
        lines.extend(['', 'КОММЕНТАРИЙ ИИ К НАБЛЮДЕНИЯМ', explanation])
    return '\n'.join(lines)


def context_review(engine, trade, block, request_id, *, allow_provider=True):
    now = time.time()
    facts = _observations(engine, trade, now)
    notes = _risk_notes(facts)
    explanation, model, failure = None, 'server-position-analysis', None
    if allow_provider and len(notes) > 1:
        try:
            explanation, model = _explain(notes)
        except RuntimeError as exc:
            failure = provider_error(exc)
    body = success_body({'verdict': _render(facts, notes, explanation, block, now),
                         'model': model, 'captured_ts': now}, request_id,
                        degraded=failure is not None, provider_failure=failure)
    body.update(mode='position_review', decision_data=block, analysis_source=(
        'server' if explanation is None else 'llm_explanation'))
    return body


def reconciliation_review(engine, trade, context, request_id):
    """Keep the execution block visible while rendering current read-only facts."""
    try:
        review = context_review(engine, trade, {'mode': 'BROKER_RECONCILIATION_REQUIRED'},
                                request_id, allow_provider=False)
    except Exception as exc:
        logger.warning('Pending-execution position review unavailable: %s', type(exc).__name__)
        review = None
    return reconciliation_response(context, request_id, position_review=review)
