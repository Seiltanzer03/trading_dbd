# Единый edge: путь разработки и критерии завершения

21.10.2026: текущий конечный пакет LLM —
[повторное использование одинаковых симуляций внутри одного разбора](AI_PROVIDER_REPLAY_REUSE_2026-10-21.md).
Обычный production-разбор на bd615 получил ответ провайдера за5.49с, но
повторная локальная проверка заняла ещё2.05с и привела к provider_timeout.
Исправление не увеличивает timeout и не сохраняет результаты допуска:
повторяются все проверки источников, риска и издержек. Профиль88passed,
независимый final review чистый; fullCI, новый exact-SHA выпуск и обычный
live-разбор ещё нужны. Четыре оставшихся блока зафиксированы в
TERMINAL_REMAINING_WORK_2026-10-20.md; ниже сохранён исторический журнал.

Текущая полностью принятая production-база: PR #435, main
`14b2fe9d3bb79138421854a83e24574c2bc6bd1d`, deploy `37982521624`.
PR #436/main8eb522ed установлен, но deploy37999591631 отказал на passive/status;
этот выпуск ещё не принят. По прямому указанию пользователя действуют
[эффективный план](superpowers/plans/2026-10-09-effective-unified-edge.md) и
[граница версии по шести блокам](UNIFIED_EDGE_VERSION_BOUNDARY_2026-10-09.md).
Они заменяют старую последовательность P1–P6, сохраняя объём исходного ТЗ.
Ниже сохраняется исторический журнал, включая старые pending записи.

Источник требований: приложенный `01-trading_dbd_unified_edge_plan_2026-10-01.md`,
разделы 1–12. Этот документ сохраняет полный объём исходного плана и не заменяет
его более узким планом предыдущего выпуска `EDGE_COMPLETION_PLAN.md`.

Историческая production-база до пакетов #404–#407: PR #403, main
`0cefc1acdb90db4af5f4c62fc813382a621f111a`, tree
`3b0805c66a53121602933c344ca60ca8bc50f761` (2026-10-06).
Ветка runtime-интеграции `feat/unified-edge-full-integration` объединена.
Конечная граница текущей версии и бюджет проверок:
`docs/UNIFIED_EDGE_VERSION_FINISH_LINE_2026-10-06.md`.
Журнал ниже хронологический: старые pending записи не заменяют текущую базу.

2026-10-06: пакет PR #404 объединён в main
`5e83860d0cc07365ca3f0745059637769b6fefa6`, полный CI зелёный (3068 passed,
4 skipped). Production deploy `37431568335` отказал при запуске: установленный
FastAPI не имеет `add_event_handler`. Это отказ интеграции, не завершённый
production-выпуск. Исправление переводит prospective FOMC worker на уже
используемый lifespan: запуск после входа в существующий lifespan, остановка
до закрытия app/store, сохранение исходного lifespan state и cleanup при
исключении. Точечная регрессия и collector-профиль: 12 passed; новый exact-SHA
CI/deploy/readiness/smoke остаются обязательными перед принятием.

## Порядок и граница текущей работы

По указанию пользователя сначала завершаем техническую интеграцию в рабочий
путь. После выпуска отдельно оцениваем эффективность модулей. Проверки
причинности, правильности расчётов, риск-ограничений, реального происхождения
данных и единственного решения обязательны до выпуска. Они не являются
доказательством прибыльности или оптимальности весов.

| ID / исходный этап | Что уже работает | Остаток / проверяемый результат |
| --- | --- | --- |
| E1 / 1 | Конфигурация 13 инструментов, 12 действий, конкретные параметры, HOLD и причины исключений | Сохранять матрицу конфигурации и provenance при новых источниках; не скрывать отсутствующие поля |
| E2 / 2 | Общая сценарная экономика, один ручной выбор, обязательные риск-фильтры | Закрыть возврат к старой экономике после отклонённого rollover-контракта; отклонённые издержки не публикуют новое решение |
| E3 / 3 | Текущий LLM скрывает quantitative winner, сохраняет 12 оценок и request/response hashes; ненулевое влияние проверено на provider-route | Сохранить независимость при расширении экспертов и bounded snapshot; настоящее пользовательское live-наблюдение отдельно, без открытия тестовой реальной сделки |
| E4 / 4 | Конечный поиск и опубликованные результаты всех 13 инструментов; крипто USD proxy имеет нулевую authority | Записывать и экспортировать точные уже полученные BinanceUSDT бары с причинным provenance; старые неверно помеченные записи не переименовывать; до достаточного точного архива криптомодели остаются diagnostic |
| E5 / 5 | Восемь адаптеров, фактические source facts, freshness/lineage/model admission, bounded production source bundle | Полный путь импорта применимых source-bound action forecasts; реальные book observations в одном сборе; каждый недоступный источник/модель имеет отдельный явный статус |
| E6 / 6 | Рабочий regime classifier, старение, инструментная применимость, уменьшение веса повторного происхождения | Исправить authority точного настроенного Binance контекста; расширяемые зарегистрированные эксперты с единым явным бюджетом 100%; новые эксперты входят в UI и ablations |
| E7 / 7 | Замороженные ablations, сравнение схем, actual path replay и UI; фактическая общая историческая когорта четыре сделки | Принимать проверенные полные broker costs без выдуманных комиссий/свопа; сохранять реальную ACK/cancel latency отдельно от модельной задержки; dynamic expert audit |
| E8 / 8 | Предыдущий exact-SHA CI, merge, deploy, readiness и isolated 12-action smoke прошли | Проверить итоговый новый tree: профильные проверки → полный green CI → PR/merge → exact-SHA production readiness/smoke и публикация источников/моделей |

## Реальные данные и незакрытые зависимости

| Семейство | Доступная роль / материал | Что нельзя объявлять готовым без данных |
| --- | --- | --- |
| Макро | Проверенные макро-факты и причинный контекст | Полный pre-release consensus, revision history и обученный net-action forecast |
| События | Фактическое календарное/событийное описание | Причинный surprise без сохранённого до публикации consensus и calibrated action model |
| Поток | Реальные разрешённые L1/tape observations; proxy venue явно указан | Брокерный CFD стакан; OFI без двух фактических последовательных наблюдений; freshness после срока 60 секунд |
| Межрыночное | Синхронные completed crypto proxy returns и их общий lineage | Независимый голос без source-bound forecast; доказанное соответствие CFD/ETF/futures |
| Позиционирование | Реальные CFTC reports с честным первым получением | Выдуманное время публикации и валидированное соответствие futures→CFD |
| Value/carry | Контракт фактических broker costs и rollover | Своп/комиссия конкретного executing account, если нет подтверждённого источника и единиц |
| Опционное | Действующее Q-distribution context и математическая механика | Физическая вероятность/VRP/dеaler positioning, выведенные только из IV/OI |
| Сессионное | Официальный NYSE календарь/DST/праздники с точной identity | Cash-index→CFD mapping и обученный net-action forecast без фактической причинной выборки |

HTTP denial не обходится альтернативным хостом, IP или переносом запрещённого
запроса на runner. Уже накопленные легитимные точные источники можно использовать
при подтверждённой identity и времени. Coinbase USD не превращается в Binance
USDT или в исполняемый брокерный CFD.

## Контрольные точки

1. Исправление отказа экономики и документирование полного остатка.
2. Интеграция реестра экспертов, точного архива и source/forecast ingestion.
3. Сквозные проверки публикации, snapshot budget, UI, risk gates и исполнения.
4. Конкретный финальный SHA, green CI, PR и production-подтверждение.
5. Отдельный этап эффективности: untouched chronological validation,
   наблюдения реальных решений, сравнение контролей и неопределённость результатов.

После каждой интеграции ниже дописывается фактический результат, тесты и
оставшийся блокер. Не переносим незавершённый источник в «готово» ради выпуска.

### Журнал текущей интеграции

- 2026-10-02: начата работа по исходному плану. Подтверждён дефект:
  `BROKER_ROLLOVER_*` не запрещал ранжирование по исходной экономике.
  Исправление блокирует все новые кандидаты и публикацию при таком отказе.
- Параллельно: реестр экспертов; exact-source crypto archive; source collector;
  broker cost contract и фактическая телеметрия подтверждений; импорт прогнозов.
- Интегрированы: дополнительные зарегистрированные эксперты с единым явным
  бюджетом, причинным receipt и привязкой lineage к фактам снимка; все новые
  компоненты сохраняются в audit/UI/ablations. Регистрация предпочтения не
  заменяет OOS/PIT admission прогнозной модели семейства.
- Рабочий API принимает локальные pinned SHA-контексты экспертов и family
  models, а полные проверенные broker costs требуют общего перерасчёта. Если
  перерасчёт невозможен, старые economics не публикуются как новое решение.
- Существующий intraday polling сохраняет точные completed configured crypto
  bars; off-host export/cache не переименовывает старые Yahoo labels и не
  обращается к denied Binance API. Объём точного нового архива ещё должен
  накопиться; диагностические USD-модели не получают authority.
- ACK/arm/cancel/decline и strategy take подтверждения записываются отдельно
  от fills; comparison экспортирует фактическое время получения и задержку,
  без выдуманных fee/slippage/broker-fill timestamps.
- Независимый review нашёл и закрывает streaming body budget, future archive
  receipt и реестр без фактического lineage. Прогноз семейства допускается
  только при совпадении с замороженным горизонтом сравнения.
- Полный broker cost feed, licensed PIT consensus и обученные family net-action
  модели всё ещё требуют настоящих входных данных. Импортный контракт готов;
  эти данные не созданы и не объявляются действующими прогнозами.

### Release gate, 2026-10-02

- Независимый read-only review закрыл два дополнительных Important findings:
  source facts должны быть получены до формирования оценки эксперта;
  HTTP redirects отклоняются до неучтённого чтения/повторного запроса.
  Оба дефекта воспроизведены RED, исправлены GREEN и перепроверены reviewer.
- Некорректный глубоко вложенный pinned broker JSON отклоняется без API crash;
  regression RED→GREEN и независимая проверка выполнены.
- Финальный локальный полный прогон: 1972 passed, один известный baseline
  failure `test_quiescent_sparse_clone_replays_wal_only_into_backup` в Python
  3.12/SQLite. Не объявляется green; тест и защитный код не отключены.
- Frontend syntax/smoke прошли; локальный real WebKit не запустился без
  Playwright. Штатный обязательный CI использует Python 3.11 и устанавливает
  Playwright/WebKit. Merge разрешён только после его полного green на final SHA.
- PR #391 выпущен: green обязательный PR/main CI, exact-SHA deploy/readiness/
  smoke/public HTTP и публикация source/math отчётов подтверждены.
  Все семь CI/production contexts — success. Подробности в следующей сверке.

Дополнительная сверка полного §7/§9 выявила остатки именно в коде, а не только
в данных: family artifact producer/PIT dataset, producer broker identity/units
и расширение comparison report. См. `UNIFIED_EDGE_REMAINING_IMPLEMENTATION.md`.
Этот остаток не закрывается наличием импортных адаптеров или green CI.

### Продолжение producer-интеграции, 2026-10-04

Ветка `feat/unified-edge-remaining`, исходный production SHA по-прежнему
`2bf3bfba598ced862dbcee05fcdcc93885a512e0`. Старые worktrees и результаты сохранены;
план не пересоздавался. Новый выпуск ещё не объявлен production-готовым.

| Задача плана 2026-10-02 | Технический результат | Граница готовности |
| --- | --- | --- |
| 1: archive | Bounded immutable episodes, совместимое продолжение реальных путей, конфликтующие identity исключаются обе | Накопление на доверенном off-host хранилище; 14-day artifacts не постоянный архив |
| 2: trainer | Fixed ridge, whole-trade purge, один fit перед обоими untouched holdouts, истинные counts/clocks, fail-closed costs/provenance | Минимум 40 независимых допустимых trade groups; exact geometry cohorts могут оставаться слишком узкими |
| 3: dataset | Причинные frozen features и net path-counterfactual labels; полная независимая position/cost evidence; original synthetic/context/horizon declarations проверяются до нормализации | Старые записи не обогащаются задним числом; TIME_STOP training binding реализован отдельной технической веткой, выпуск ещё не подтверждён |
| 4: packaging/runtime | Filesystem-only pipeline, pinned SHA/hash context, geometry admission, явная unavailable диагностика, private-gated workflow | Автоматическая активация модели не включена; public repo не экспортирует private account data |
| 5: comparison | Общая парная cohort, legacy/ablations, HOLD distribution, groups/transitions/ACK/cost breakdown | Portfolio drawdown/profit unavailable без settled portfolio ledger; replay не broker fill |
| 6: position producer | Независимый bounded pinned read-only импорт до cost ingestion, identity/units/fraction/clock guards | Настоящий executing broker/account feed пока не предоставлен и не настроен |
| 7: family coverage | Восемь существующих source adapters и реестр prerequisites; оригинальные источники/время/mapping не подменены | Earnings/consensus/text novelty/reaction, lag/breadth, OI/fund-flow history, valuation/forwards, CFD calendars и physical/VRP требуют настоящих входов и части дальнейших feature producers |
| 8: выпуск | Проверки и независимый final review выполняются на итоговой интеграции | Mandatory exact-SHA CI, PR/merge/deploy/readiness/smoke ещё должны пройти |

Свежие проверки: 243 baseline-profile passed; trainer review finding о global
macro/event согласован с действующим adapter и закрыт RED→GREEN, 148 profile
passed; 42 dataset review regressions RED→GREEN, 131 dataset passed; frontend
42 syntax/smoke commands passed. Первый полный интеграционный прогон:
2421 passed, 4 skipped, один известный Python3.12 SQLite/WAL failure
`test_quiescent_sparse_clone_replays_wal_only_into_backup`, воспроизведённый также
на старой baseline worktree. Storage guard и тест не изменены/не отключены.
После дополнительной правки runtime applicability требуется новый final прогон.

На сохранённом read-only real export pipeline принял 32 archive episodes из
14 distinct trades; dataset вернул 0 admitted rows и 0 models: 25 snapshots без
полной frozen geometry, 4 без independent position evidence, 2 с invalid
execution range/direction, 1 с несогласованным price/R. Runtime artifact не
создан. Эти результаты не означают оценку эффективности или прибыльности.

Переносимая affine-R геометрия реализована локально отдельной веткой 2026-10-04;
её review/CI/release ещё должны завершиться. Остаются learned geometry
conditioning/support ranges и причинные исторические feature producers при
наличии исходных observations. Остаются входы: реальные
позиция/расходы брокера, lawful PIT consensus и проверенные source mappings,
достаточная выборка и доверенная закрытая off-host среда. Эти пункты нельзя
считать завершёнными вследствие green CI или наличия import boundary.

Дополнительный runtime applicability finding закрыт: explicit context-only и
несовпадающий/некорректный horizon оригинального source, supporting consensus и
официальных macro roots/containers сохраняются в provenance и запрещают голос
соответствующих linear/conditional forecasts. Контекст остаётся видимым; source
без таких деклараций сохраняет прежний контракт. 88 regression cases RED→GREEN,
197 profile tests passed. Ни один признанный Important finding не оставлен без
исправления перед final CI.

Финальный полный локальный прогон после applicability fix: 2525 passed,
4 skipped, тот же baseline SQLite/WAL failure; других ошибок нет. Final tree
готовится к draft PR; официальный Python3.11/real WebKit CI остаётся обязательным
перед merge. Никакая production-готовность по локальному прогону не заявлена.


2026-10-04: отдельная техническая ветка закрывает TIME_STOP family-model binding.
Original concrete candidate и observed-path counterfactual label сохраняются;
relative key учитывает точный offset и присутствие явно заданного timeout.
Дробный timeout нормализуется по точной forward producer formula, geometry
использует тот же проверенный TIME_STOP descriptor. Trainer перепроверяет
retained binding, runtime после exact geometry/horizon admission переводит его
в текущий concrete candidate_id. Legacy artifacts, risk/cost checks и OOS floors
сохраняются. Это реализация контракта, а не обученная модель или результат
эффективности; отсутствие фактических входов остаётся блокером.


2026-10-04: PR #392 завершил официальный CI (2526 passed, 4 skipped),
main CI/staging/deploy, exact readiness, functional/public smoke и exact-SHA
публикации источников/математического отчёта. TIME_STOP PR #393 прошёл независимый
review без Important/Critical findings, 437 профильных тестов и официальный
Python3.11 CI (2561 passed, 4 skipped) с real WebKit. Локальный Python3.12:
2560 passed, 4 skipped, прежний SQLite/WAL failure. Его delivery/readiness прошли;
AI functional smoke вернул 422 INVALID_POLICY_INPUTS за 13.842 s при лимите 12 s.
Проверка isolated 12-action fixture прошла без orders, paid calls и изменений
реальной позиции. Это не полностью принятый выпуск.

Узкое исправление PR #394 проверяет явно объявленную недоступность авторитетной
цены до изменения позиции, тяжёлого enrichment/provider work и публикации.
Ответ — отдельный retriable 503 authoritative_price_unavailable. Smoke проверяет
его точный отрицательный контракт отдельно от успешного verdict; произвольные
422/503 и ответы с опубликованным решением остаются отказами, лимит 12 s и
положительная isolated 12-action проверка сохраняются. 34 регрессионных случая
проверяются RED→GREEN через CI отдельной ветки, поскольку локальная среда
исполнения недоступна. Final acceptance фиксируется в PR по фактическим checks.
Raw live quote availability и frozen source authority имеют разные значения;
кэш не перестраивается и authority не повышается через сравнение этих флагов.
Остатки переносимой геометрии, causal historical features и реальных входов
сохраняются; эти изменения не доказывают эффективность или прибыльность.


2026-10-04: статус PR #394 выше уточнён фактическим acceptance. Main
`29bbb28a692d2ef37cae4129b6c632735a52c579` прошёл main CI `37202760946`
(2595 passed, 4 skipped), deploy `37202917087` с readiness/functional/public
проверками; source `37203959101` и math `37203957738` опубликованы на том же
pinned SHA. Read-only inventory `37203996160`: 65/96 DATA_READY, 27 с
недостаточной independent evidence. Coverage не является доказательством
эффективности или прибыльности.

Отдельная текущая ветка реализует `edge-family-affine-r-geometry-v1` для
CLOSE_10/25/50, EXIT и relative TIME_STOP. Original concrete candidates,
observed-path net labels, cost/position proof, purge/holdouts/floors и runtime
risk admission сохраняются. Descriptor equality снимает только абсолютную
price partitioning: разные R-state/exposure/horizon/instrument/direction,
barrier/candidate topology и nonprice parameter presence остаются отдельными.
Extended price actions и legacy artifacts сохраняют exact geometry. Trainer
перепроверяет bounded frozen proof, original candidate membership и independent
position consistency; artifact/runtime/packaging отклоняют unknown/partial
extensions и unsupported portable actions. HOLD остаётся replay control.
Новые artificial contract fixtures не являются broker outcomes.

Локально focused portable/dataset/training/adapters/TIME_STOP/pipeline:
495 passed после initial 30 failed/1 passed и дополнительных test-first
hardening/namespace/canonical regressions. Два независимых read-only review
(task и весь feature diff) прошли без Critical/Important findings. Полный
локальный Python3.12: 2652 passed, 4 skipped, прежний baseline SQLite/WAL
failure; storage guard и его тест не изменены. Frontend syntax/smoke passed.
Mandatory official Python3.11/real WebKit CI и новый release ещё требуются. Реальные позиции/расходы брокера, lawful PIT consensus, проверенные
source mappings, достаточная выборка и закрытая off-host среда по-прежнему
требуются. V1 не обучает geometry conditioning и не extrapolates geometry.

### Portable geometry final acceptance, 2026-10-04

PR #395 supersedes the earlier pending-release note. Main
`9733ca81e8f81925c85274566a87c07b8de1ec6f`, tree
`3fedfe84e12c03a48290a522d2175bb8bea13cf3`, passed mandatory official
Python3.11 CI (2653 passed, 4 skipped), real WebKit, main CI `37219195480`,
staging `37219379444` and deploy `37219379434`. Readiness, isolated 12-action,
functional/public checks passed with zero orders/paid calls/real-position mutations.
Actual AI unavailable-price response was authoritative retriable503, 14ms<12s,
with no decision published. Source `37220393387` and math `37220391535`
published on that exact pinned SHA. Coverage inventory `37220444946` reported
65/96 DATA_READY, 27 insufficient independent evidence, 2 G1M_ONLY and
2 QUALITY_ONLY; family models remain zero. Coverage is not efficacy.

### Causal family history implementation, 2026-10-04

- Bounded pure historical producers now calculate signed positioning delta and
  report age, actual Coinbase USD five-minute returns lagged one minute, fixed
  ordered relative-return differences and related crypto peer breadth.
- Collector freezes received response hashes and compact proof using existing
  GETs; original COT histories, linked returns and proxy declarations remain.
  CFTC→CFD mappings stay unvalidated and cannot bypass admission.
- Adapter recomputes before admitting extended sources; runtime checks proofs
  against immutable bundle capture and the unchanged 8,000-byte selected-fact
  cap. Constituent applicability remains binding in derived and legacy features.
  Frozen dataset replay never reads future path observations into features.
- Deterministic RED evidence and focused GREEN verification are preserved in
  `.superpowers/sdd/2026-10-04-causal-family-history/task-1-report.md`. Fresh review,
  broad exact-tree checks and mandatory exact-SHA official CI/release remain
  integrator gates; this entry does not claim deployment or predictive efficacy.
- Still open: general event novelty/reaction, valuation/forwards, index
  constituent breadth, empirical learned lead-lag conditioning, real source-bound
  family calibration and external genuine flow/OI series. No profitability claim.

Causal-history task review found mapped target breadth and context-only position
admission defects; both fixed and scoped re-review approved. Fresh whole-feature
review found trainer nested-proof admission gap; shared bounded receipt/identity/
hash/applicability validation now closes it and fresh final fix review approved.
No Critical/Important finding remains. Final changed scope:526 passed. Root
broad Python on343f53f:2715 passed,4 skipped,known unchanged Python3.12 SQLite/WAL
baseline failure;42 frontend checks passed. Full official final-tree Python3.11/
real WebKit and exact-SHA release are still required. Evidence and decisions:
`docs/superpowers/reviews/2026-10-04-causal-family-history.md`.

### Causal history accepted baseline, 2026-10-05

PR #396 supersedes the earlier pending-release history note. Accepted main
`0481fae4f4d6bc5ca5fbd2349babba85869af95c`, tree
`6e6d196cd4c3f473c744b6890a24915b20cc2798` (local content-equivalent
`9c8fde4c502949d3f26ac4b2be2eeeb299f4ee19`) passed official Python3.11 CI
`37227153708` (2757 passed, 4 skipped), real WebKit, staging `37227371138`
and deploy `37227371140`. Delivery/readiness/functional/public and isolated
12-action checks passed with zero orders, paid calls or real-position mutations.
Source `37228433324` and math `37228431773` were published for that exact SHA;
all seven CI/production contexts succeeded. Source models remain zero across 13
instruments; inventory `37228476233` reports 65 DATA_READY and 27 insufficient
independent evidence. Optional EDE v13 run `37230075582` was shut down by the
runner after computation, before publication, without an assertion failure or
blind rerun. This does not change mandatory acceptance or prove effectiveness.

### Observed event reaction scoped implementation, 2026-10-05

The prospective producer now reads immutable actual first FOMC receipt and copies
the existing configured locked feed batch, without new fetching or old snapshot
enrichment. Its bounded proof preserves actual Binance USDT/Yahoo FX identity and
the explicit configured-market-context/non-broker role. Consecutive completed
closes produce observed 1m/5m returns and start delay, with conservative support
windows and one shared release dependency group. Legacy surprise still requires
strictly prepublication matching consensus.

New snapshots append the bounded packet before review identity; combined selected
facts above 8KB leave existing facts unchanged and explicitly refuse attachment.
Runtime validates at immutable bundle capture, adapter recomputes at review, frozen
dataset replay stays independent of future paths, and trainer recomputes values,
support manifests, configured identity, clocks and applicability. No risk, cost,
geometry, OOS, purge or sample floor was changed. Missing models remain zero vote.
Saved RED/GREEN and scoped verification are in
`.superpowers/sdd/2026-10-05-observed-event-reaction/task-1-report.md`; fresh task/
whole-feature review and root broad/official exact-tree CI/release are still
required. No genuine qualifying frozen release/target-price pair was established
by the prior source audit, and these artificial fixtures do not create one.
Broader mappings/broker equivalence, lawful PIT consensus, calibrated event action
models, general text novelty, value/carry and sufficient independent observations
remain explicit residuals; no profitability or causal-effect claim is made.

### Bounded optional reaction capture and request diagnostics, 2026-10-05

Optional reaction capture now has a fixed 0.25-second API budget including shared
executor queue time. Capture receives only a private bounded input projection;
only a timely completed result can commit the owned source/audit fields. Existing
source facts survive refusals, cancellation and late completion. Engine-local
admission prevents overlapping optional work until an already-running worker
actually completes. Received-release reads try the shared store lock for the
whole read; feed capture tries its lock and checks the 4096-bar bound before
copying. Historical/admissible reads and shared SQLite settings are unchanged.

A focused warning-level structured trace correlates materializer preflight,
route stages, actual thread submission/start/end and final response status with
one server-generated request ID. It emits only stage names, monotonic timings,
status and exception class; no request/source/financial payloads or exception
text. Diagnostic sink failures preserve success/error/cancellation behavior,
and direct no-argument route calls remain compatible.

Local event-controlled regressions reproduce and cover lock waits, executor
queue budget, late/cancelled work, immutable review bytes, oversized/malformed
input and sanitized traces. Evidence and scoped verification are preserved in
`.superpowers/sdd/2026-10-05-ai-request-latency/task-1-report.md`. These defects do
not establish the cause of PR #397's production POST timeout: its saved log has
no actual request stage trace. Provider guard6s/8s, acceptance12s/transport14s,
risk/cost/geometry/proof/sample gates and zero missing-model votes remain.
Fresh task/whole-feature review, root broad verification, mandatory exact-tree
CI and same-SHA production acceptance remain required; no release acceptance or
predictive efficacy is claimed here.

### PR #398 accepted baseline, 2026-10-05

This supersedes the latency release-pending note above. PR #398 passed mandatory
official CI, merge/deploy, readiness/functional/public/orchestration checks and
exact-SHA source/math publications; all seven required production contexts were
green for main `e574f4622639b09517ce7ee51c8eb536a7ede2cd`. Actual AI smoke was the
accepted authoritative-price-unavailable 503 in 112ms; the positive isolated
12-action fixture made zero orders, paid calls or real-position mutations.
Neither deployed trace observations nor causality of the earlier timeout are
claimed. Source liveness and predictive efficacy remain separate residuals.

### Native FOMC policy-sentence novelty implementation, 2026-10-05

The new native reader selects the newest publication/vintage and its exact frozen
predecessor, validates both original normalized body hashes and native identities,
and requires both first HTTP receipt and first local materialization before
capture. Text is bounded before SQL materialization; current publication,
not import/fetch time, starts the four-hour freshness window. Invalid newest
records never fall back to an older pair.

The frozen versioned extension retains each complete original target-rate
decision sentence, offsets and distinct projection digest. It calculates only
unsigned token-set Jaccard distance. Adapter/runtime/trainer validation
recomputes the metric, exact normalized metadata and original release bindings;
immutable dataset replay uses frozen bytes. Original full-body hashes remain
lineage verified at the store, rather than being authenticated by a snippet.
Invalid explicit extensions reject the whole record before any event feature
is inserted; consensus requirements for surprise and missing-model zero votes
remain unchanged.

Reaction and novelty share the existing single private 0.25-second capture owner
and deadline, with independent outcomes/audits and one timely commit. Prior facts
survive combined byte refusal, cancellation, timeout and late completion.
Synchronous reaction, risk/cost/geometry, sample/OOS/purge floors, acquisition,
refresh cadence and provider limits are unchanged. No new source/model pool,
weight, dependency or network path was added.

Local affected profile: 616 passed with one existing Starlette/httpx deprecation
warning; RED/GREEN and author self-review are recorded in
`.superpowers/sdd/2026-10-05-fomc-policy-sentence-novelty/task-1-report.md`.
Fresh independent task/whole-feature review, root broad checks and mandatory
official exact-tree CI/production acceptance are still pending for this feature.
No actual native pair, fresh event coverage or semantic/predictive effect was
established. Daily offhost generation/hourly polling and bundle validity remain
timely-source coverage blockers; full-statement semantics, lawful PIT consensus,
calibrated event action models and sufficient independent observations remain
residuals. These artificial contract fixtures do not prove profitability.

### PR #400 accepted baseline and CFTC OI continuation, 2026-10-05

PR #400 merged main `c85585f78afc6909796b1afbd12c2692ff1557d3`, tree
`8c1b469c3af1d6e8f549ec32fac18c0fc1c6e98b`. Official PR/main CI: 3020 passed,
4 skipped, one existing warning; real WebKit and all seven required contexts
succeeded. Deploy `37360246698`, source `37362684451`, math `37362681192`
and post-research `37362687781` passed for this exact SHA. Actual AI returned
`503 authoritative_price_unavailable` in 78ms, no decision published. The new
400 reached-barrier path is proven by producer→API tests, not this live request.
Precision and terminal-event preflight do not imply broker fills or restored
price authority. PR #399's earlier failed smoke is superseded by this exact-tree
release acceptance, without claiming the old request's undocumented root cause.

Next bounded §7 addition retains CFTC total futures open interest and its
immediate-report change from the already fetched body. It uses the existing
position history contract and shared dependency group, separate OI namespaces,
conservative first-seen clocks and unchanged CFTC→CFD mapping refusal. Missing
or malformed OI keeps the original noncommercial positioning record. No extra
GETs, model votes, learned edge or profitability are implied. The source
producer/profile is implemented; final review, official exact-tree CI and release
acceptance remain pending until evidenced in the new PR. Missing independent
executing-broker inputs, consensus, applicable mappings and model samples remain
explicit residuals of the original plan.

### External agent package review, 2026-10-06

See `docs/UNIFIED_EDGE_AGENT_REVIEW_2026-10-06.md` for factual acceptance and
original eight-stage reconciliation. OI deterministic series identity is
accepted independently. The event branch is rejected for prefetch receipt
backdating, unaccounted acquisition and missing native first-receipt persistence;
its implementation is excluded from this release, not declared complete.
Readiness audit now includes all configured 13×8 cells, explicit missing
captures/families, capture freshness, mapping refusals and separate source/model/
forecast status. Missing sample counts and active runtime votes remain null/
NOT_REPORTED. Existing terminal audit/UI distinguishes input from forecast.
The off-host source workflow saves the matrix with input hash and exact code SHA.
Profile526 and node syntax/render smoke pass; official final-tree CI and new
production acceptance remain pending until recorded. No new live data/model
coverage, trained forecasts, executing costs or profit is asserted.

### Native FOMC same-URL revision ingestion, 2026-10-06

A verified revised official page at an already-known dated URL was ignored by
historical off-host ingestion before reaching the immutable native store. The
regression reads an actual-schema verified file, reparses/hashes all bodies,
imports two originals, then a changed same-URL body with later actual receipt;
baseline refused to add the third row. Ingestion now delegates URL/body identity
to the existing native store, which retains the original immutable receipt and
materialization, caches exact duplicates, and adds a changed verified vintage.
The actual bound loader, parser/strict predecessor store and clock guards remain.
RED1 failed; affected native/offhost/novelty profile110 passed. Independent review
and official final-tree CI/release still pending. Acquisition cadence/transport
is unchanged and timely prospective event coverage is not declared complete.


### Storage remediation and prospective observability, 2026-10-07

Accepted runtime baseline: main `6b047e45a6653bb15c52ea95c030e6117da2e11b`,
with exact-SHA deployment/functional smoke run `37434556616`. The finite math
and comparison reports remain historical evidence at their recorded source
SHA; no new profitability, crypto mapping or family model is asserted.

External operational cleanup run `37546490117` removed retired runner files,
raising free space from 372,940,800 to 1,790,099,456 bytes. The logs show a
runner **restart**, not reload. Run `37547972224` repeated that restart; these
operations must not remain in a diagnostic workflow triggered on main push.
PR #407 restores read-only diagnostics and removes hardcoded acceptance leases
and cross-workflow research dispatch.

Run `37548024889` exported 16,616,505,344 bytes off-host and logged
`OFFHOST_BACKUP_VERIFIED=1`, object
`backups/v1/daily-slot-6/snapshot.sqlite3.gz` in the configured private Yandex
bucket. Export, upload and immutable-input verification succeeded. Overall
research failed: after an EDE discovery summary, the runner reported exit 143
and a shutdown signal; publish/handoff did not run. The cause of the runner
shutdown is not established. A summary log is not a successfully published
research artifact. Completed backup manifests and discovery outputs are now
checkpointed before later expensive work; publication still requires the whole
audit to pass. This repair does not re-export the already verified database.

Ten native deterministic FOMC records and historical bootstrap status do not
prove current prospective delivery. The existing macro status API now exposes
`fomc_prospective`: the worker's in-memory capture hash, exact publication SHA,
receipt/materialization clocks, stored/skipped counts and current admission
reason. It performs no request-time SQLite, file or network access. Historical
bootstrap errors remain distinct. Focused profile: 19 tests passed; official
final-head CI and release acceptance for PR #407 remain pending until evidenced.



### Выпуск исправления разбора и bounded P2/P3 readiness, 2026-10-07

PR #410: согласованы экономика общего сравнительного банка, отдельный bridge
контроль и независимая консервативная проверка допуска. Source lineage quant
показывает реально использованный банк; bounded compaction сохраняет metric
identity, малые веса не округляются до нуля, flat LLM preference не получает
голоса. Self-confidence не подменяет calibrated accuracy. Риск/издержки и
исходный отказ admission не ослаблены. Независимый final review одобрен;
CI PR run37590901100: 3098 passed /4 skipped, real WebKit green. Main CI
37615234667 и deploy37615509675 green; readiness/function/public HTTP и все
семь обязательных production contexts green. Public management_ui.js byte-for-byte
соответствует выпущенному source. Post-research37617817743/G1M37617852126 green.

Exact-SHA math37617807999 и source37617811579 опубликованы на b41a5a1;
source bundle: 13 инструментов, models_produced=0. FOMC37617814632 опубликован
и native materialization принят: capture digest
 d52a314d897dc81e77d688a69d80104a5ce5784f81a51e6d7d247eab44020521,
materialized_at1791374532.5897613, admissible=true, WITHIN_TARGET. Это одна
свежая доставка, не доказательство cadence. Пользователь подтвердил отсутствие
отдельной площадки scheduler; на тот момент P1 BLOCKED до появления такой площадки.

Без новой выгрузки использован existing comparison artifact11468461697 из
run37590901260 (его headf06eb83 имеет тот же code tree). Existing family pipeline
один раз выполнен off-host: 32episodes/15trades, 0 admitted action rows, 0 models,
нового runtime artifact нет. Dataset exclusions26 incomplete geometry,4 missing
independent position evidence,1 invalid range/direction,1 price/R mismatch.
31 structural snapshot validations не являются31 training rows. Pipeline contracts
47 passed. Два snapshots содержат официальные macro facts; consensus/reaction/
novelty имеют отдельные недостатки. P2 EVIDENCE-GATED в этой bounded выборке,
не global no-signal conclusion. Исторические overlays не подмешивались.

Ограниченный P3 preflight тех же inputs:1 intermarket packet/16features,
3 completed source histories; session calendar packets0,31 derived contexts
требуют holiday/early-close calendar. Forecasts/causal training joins0. Coinbase
source context не доказывает executing-broker equivalence. P3 EVIDENCE-GATED
для выбранных snapshots; другие инструменты/полный архив этим не проверены.
Подробные aggregate результаты, scope и digests:
`P2_EXISTING_SAMPLE_AUDIT_2026-10-07.md` / `.json`.

Runtime код в readiness-аудите не изменялся, DB/production writes и network/LLM
calls pipeline=0. Raw broker/account snapshots не включены в новые отчёты.
Следующий шаг — отдельная проверка доступных синхронных P3 входов и календаря
по locked plan; повторить тот же поиск/обучение без новых входов нельзя.


### P3/P4: существующий all-13 source capture, 2026-10-07

Следующий finite source audit использует уже опубликованный artifact11480592477
из run37617811579 exact b41a5a1, capture1791374394.2332888. Межрыночные factual
features16/target на всех13, forecast0; crypto context не target broker prices.
NYSE cash calendar packets3 отвергнуты по неподтверждённому CFD mapping,
session features/forecasts0. P3 EVIDENCE-GATED в этой проверенной базе.

P4: BTC/ETH/SOL имеют один book packet с реальной последовательной top pair
и один неполный tape page каждый. Интервалы2.296608/3.836987/2.300446s,
trades437/420/38, window_complete=false. Mapping validated=false; все6packets
отвергнуты, у остальных10 packets0. P4 заканчивается UNAVAILABLE для broker-CFD
forecast; sampled top flow не full incremental OFI/CFD book.

P5 preflight: CFTC XAU/XAG/EURUSD fetched/parsed, historical receipt first-seen
не backdated, mapping unvalidated; carry packets в bundle0. Это не вывод об
отсутствии executing-broker cost import. Следующая задача: bounded P5 проверка
сохранённых broker carry/cost provenance, units и отсутствия double counting.
P6 этим не закрыт. Runtime diff/training/activation/новые LLM и полный CI0.
Детали и all-13 matrix: P3_P4_EXISTING_SOURCE_AUDIT_2026-10-07.md / .json.

P5 bounded cost inspection дополнен на existing32 reviews: broker rollover
schedule/execution cost context/position execution units top-level0/32;17
candidate rollover audits BROKER_QUOTE_UNAVAILABLE,2 context audits
BROKER_EXECUTION_COST_CONTEXT_UNCONFIGURED. Existing contract требует causal
quote/units/coverage, included_in_base_costs исключает повторное списание.
Новый behavioural test не выполнялся, model carry не выдуман. P5 EVIDENCE-GATED
в выбранных inputs; остальной архив не проверен. Следующий пакет P6.


### P6: bounded calibration truth and identity, 2026-10-07

Reused math artifact11480028705 exactb41; no repeated search. JPY100 NO_WEIGHT,
crypto diagnostic-only mapping-unvalidated despite some supported math heads.
Calibration GET: models0/fitruns0/predictions0, reported Qeligible718, errors147.
Materialized presentation falsely showed FITTED_UNVALIDATED, hardcoded periods/
expiry0, omitted errors and diverged from canonical labels/CDF/effectiveN.
Fixed bounded eligible projection/shared G1C stats/gates without model fit or
authority change. Regression4 red before fix; profile19passed. Final CI/release
evidence remains separate. P6 empirical EVIDENCE-GATED. Detailed scope:
P6_EXISTING_CALIBRATION_AUDIT_2026-10-07.md / .json.

### P6 release blocker: obsolete health-dispatched recovery, 2026-10-07

PR411 merged1b9dedfa, final treeb7bc5361, CI37625077891:3102passed/4skipped,
WebKitgreen. MainCI37625593931 and deploy37626130762 accepted delivery/readiness/
smoke/publicHTTP/all7contexts. Source37628550606, FOMC37628553001,
post-research37628555744/G1M37628611823 green.

After acceptance, health workflow37626728407's older dispatch (made during
startup) ran queued recovery37626780640. Its manual-event branch bypassed the
healthy exact-SHA guard, stopped the serving terminal at13:27Z and refused
rotation while trades.db remained open. No authoritative deletion/rotation
occurred; restore_service_on_exit attempted a restart. Math37628547881 completed
its runner computation but failed publication on localhost connection refused;
upload artifact was skipped. This run is not reported as a delivered model.

Minimal blocking fix: the existing on-host exactSHA+active+HTTP200 guard applies
also to workflow_dispatch, preventing a stale health request from stopping an
already recovered/accepted service. Unhealthy recovery, CI authority, serialized
execution and all database protection remain. Real bash guard regression failed
for healthy manual dispatch beforefix;4behavioral+existingworkflow tests19passed.
No repeat math search or manual production writes were launched to mask the
failure. New final-revision CI/release evidence remains separate.

## 2026-10-07 — P1 independent-host transport preparation

User supplied spare host 212.193.24.125 with an unrelated existing project.
One bounded SSH attempt returned Network is unreachable before authentication;
no credential use, host inventory or server modifications occurred. Historical
absence-of-host blocker above is superseded by an offered but unreachable host.

Prepared dedicated systemd service/timer and bounded forced-command FOMC SSH
transport. Independent review found delayed-producer overwrite; fixed with one
shared receiver for GitHub and spare, flock and same-SHA monotonic captured_ts.
SHA, health, freshness/body/digest, refusal and bounded stdin remain mandatory;
no shell/SFTP/forwarding privilege is needed on the new key. Other report
publication paths and evidence/authority gates are unchanged.

Transport/capture/exact-SHA/release-workflow profile: 37 passed. Read-only
independent re-review found no remaining blocker. Systemd configuration parses;
local missing target venv prevents an installation claim. Detailed isolated
activation and rollback: docs/P1_INDEPENDENT_FOMC_SCHEDULER.md.

P1 is NOT complete: no spare deployment, native materialization confirmation or
consecutive 600-second delivery receipts. Required next evidence is host access,
resource/network/time inventory, dedicated key installation and actual observed
receipts. Release evidence for this code is recorded separately in its PR.

## 2026-10-08 — P2/P3 causal-contract package

P2 family trainer previously counted different trades on one official release
as independent train/OOS groups. Explicit release dependencies now connect
trade groups transitively before chronological split and whole-group purge.
Existing group floors, costs and OOS score requirements remain; generic source
IDs and unused provenance do not inflate or erase independent groups.
P3 rejected/older calendars no longer erase or misalign an admitted session
context with its freshest features. Six regressions red on baseline; unused
provenance regression red on intermediate code; combined profile685passed.

Fresh inventory37684749072 exactfc657:78120observations/22533resolved,
macroFOMC3independent releases, numeric4–5perfeature; coverage is not a family
model. Existing research37687814068 continues off-host without duplicate work.
New forecasts/trained models/authority are not asserted. Full scope and all
P1–P6 readiness: P2_P3_CAUSAL_CONTRACT_CHECKPOINT_2026-10-08.md.
Exact final CI and release evidence belong in the package PR.

## 2026-10-08 — Overnight P2–P6 admission/economics package

Finite user-authorized combined package closes explicit label-clock and integer
OOS admission (P2), stale book rewrapping (P4), executing carry identity/units
(P5), and expiry crossing during option prediction writes (P6). Existing gates,
legacy omitted-context compatibility, source/action set and authority remain.
Independent review identified SQLite writer-wait boundary: fixed with writer
reservation before deadline check and real contention/transaction controls.
Final integrated profile558passed; final revision CI
and exact-SHA acceptance belong in PR. Fresh existing EDE pass1 discovery:
8063 eligible rows,3960 hypotheses,119 outer candidates,0 all-gate passes.
Baseline inventory37696953612:78195observations/22552resolved; macro release
counts still insufficient. Full evidence/remaining P1–P6 boundaries:
NIGHT_EDGE_CONTRACT_CHECKPOINT_2026-10-08.md.

## 2026-10-08 — Immutable transition loading package

Existing overnight audit37705574141 completed discovery, then transition was
cancelled by runner shutdown at01:17:46Z. Root cause is unproven. Reproduced raw
JSON amplification is removed: immutable source batches32, requested-ID frozen
augmentation batches128, and horizon-local15/30/60 inputs retain unresolved
transform context. Rows, coverage, baseline counters and fingerprint match.
Mutable/live source extraction remains atomic under lock after independent
review and an indexed same-connection mutation regression. Profile106passed.
Synthetic real SQLite augmentation allocation control:17270825 to900475bytes;
not market evidence or a total-memory guarantee. Exact CI/release evidence belongs
in the package PR. No new gate passes/models, scheduler, sources or search budget.

## 2026-10-08 — P2/P3 source/outcome/forecast causal-chain package

Three finite tasks preserve actual receipt and declared availability separately,
reject conflicting explicit imported outcome units/origin/execution assumptions,
and carry/check their canonical semantics through model packaging and runtime.
Legacy omissions stay compatible; prepublication consensus and OOS gates remain.
False surprise, normalized late receipt, wrong-unit/origin fitting and artifact
votes were reproduced before changes. Combined profile1015passed20.46s.
Fresh inventory37734156374 exact54988fc:78615observations/22642resolutions,
65DATA_READY/27insufficient-independent/2G1M-only/2quality-only features; coverage
is not trained family edge. Existing frozen audit37736484124 continues without
duplicate export/research. Factual P1–P6 chain and concrete input boundaries:
FAMILY_CAUSAL_READINESS_2026-10-08.md. Final review/CI/release evidence in PR.
# 2026-10-08 — Current research snapshot from a verified historical seed

Support package for the existing mathematical/discovery audit, not a new source
or model search budget. Accepted parentPR421/main3a7e040; source/mathematical/FOMC
publications match that SHA. Earlier audit37736484124 exhausted the unchanged
1GiB filesystem reserve before discovery/transition; WAL alone is not proven
as the cause.

Restore explicitly verifies an existing live storage slot as a historical seed,
without full-backup retirement authority. Current SQLite refresh revalidates
bytes, retains old source clocks/SHA separately, and writes fresh research
cutoff only on success. Run-owned origin PID/birth/executable cleanup is confirmed
before fresh manifest; primary abort errors survive cleanup errors. Capacity
reports filesystem free and WAL growth separately. No live DB/WAL deletion,
reserve relaxation, new storage resources or duplicate manual research.

Plan/verification boundaries: LIVE_SNAPSHOT_SEED_PLAN_2026-10-08.md. Actual pinned
copier/protocol/wrapper integration passed locally; native process cleanup is
required in final CI due sandbox PID/proc mismatch. Actual production adequacy
and transition recovery remain pending this package's release/automatic chain.

## 2026-10-08 — Verified export and finite discovery/transition result

PR422/main77407e8 passed required release/publication receipts. Automatic
37753286968 completed actual stored-slot verification, seeded live refresh,
confirmed origin exit and immutable17117564928-byte input;1GiB reserve retained.
Discovery3960hypotheses/8126eligible rows/116outer candidates/0allgatepasses;
transition1392hypotheses/21innerFDRpasses/0stabilitypasses,2EARLY_CONTEXT.
Full actual receipts and P1–P6 boundaries: EDGE_AUDIT_CHECKPOINT_2026-10-08.md.
Active-edge37761416181 continues; no duplicate manual search or profit claim.

A deterministic ranking regression reproduces valid zero delta being treated
as a missing metric in both per-horizon and combined transition lists. The owned
ranking now distinguishes zero from None, retains missing penalty/ID tie-break
and unchanged admission/authority. Three regressions RED→GREEN; combined
transition/loading/discovery/selective/comparison profile115passed1.42s.
Final review/CI/release belong in the correction PR; not inferred here.

## 2026-10-08 — P2 bounded refresh of retained historical outcomes

Private history retention now feeds incomplete frozen-horizon review identities
back into the existing read-only exporter. Indexed probes admit only reviews
with newer actual path observations; at most half of the32 export slots refresh
history, leaving at least half for the existing recent/instrument/time selection.
Complete, truncated or unusable frozen horizons are not repeatedly requested.
Snapshots/features/source clocks remain original; actual paths still obey the
frozen horizon, every-point and first-bracketing-observation contract. Identity
conflicts remain tombstoned and model/cost/OOS gates are unchanged.

Real SQLite regressions reproduce an old review falling outside the latest512
metadata window and demonstrate private restore→export→append-only merge. Public
output adds numeric requested/refreshed counts only; IDs and raw paths remain
private. Combined archive/export/dataset/training/runtime profile523passed7.97s.
This repairs one missing historical-outcome link in P2/P3; it does not create
missing broker costs, consensus or forecast votes. Final release/actual refresh
receipts are recorded in the package PR.

## 2026-10-08 — P3 retained-history readiness by configured instrument

The existing private pipeline now emits a bounded intermarket/session matrix
for all configured instruments. It distinguishes retained and usable frozen
reviews, admitted causal-feature reviews, verified complete executing-cost
reviews, net-action label reviews, and training cohorts/models. Actions from
one review are counted once; independent-group coverage is the maximum of one
cohort, never a sum across actions, geometries or horizons. Packaged models are
explicitly not active production models.

This projection reuses already assembled archive/dataset/training artifacts and
existing frozen snapshot, source/mapping/clock/scope and cost validation. No
network acquisition, replay or model fitting is repeated. Public output has
configured instrument/family names, bounded numeric counts and fixed status
codes only; raw snapshots, trade/review IDs, feature values and provider reasons
stay private. Historical coverage is explicitly separate from live freshness.
Unusable frozen geometry is not mislabeled as an unavailable market source.

Profile588passed8.47s; real replay output counts, no-repeat-replay, privacy,
context/future exclusion and byte-bound controls. Final CI, release and actual
per-instrument production result belong in the package PR. This describes P3
input/evidence boundaries; it does not claim new models or net profit.

## 2026-10-08 — P4 sampled liquidity measurement and historical chain

Existing two-top observations now preserve venue and canonical sampled scope in
feature provenance and frozen training rows. Limited tape features preserve
window completeness; neither packet is full incremental OFI or executing CFD
book evidence. Source mapping, clocks, 60s age, costs, labels and OOS gates stay.

The existing private pipeline projects P4 order_flow readiness for all13
configured instruments alongside unchanged P3 contracts in ONE bounded frozen
validation pass. No duplicate replay/fitting/acquisition. Retained versus usable
reviews, admitted inputs, complete broker costs, distinct net-label reviews,
maximum single-cohort groups and packaged models have separate counters; absent
sequential input/mapping has an explicit status, not a no-signal claim. Public
output stays fixed names/counts/enums under existing16000-byte bound, with no
private source/position IDs. Historical coverage is not current live readiness.
Final release and actual private-run evidence belong in the package PR.

## 2026-10-08 — P5 executing carry quote contract

The value/carry source adapter now uses the existing rollover matcher for
explicitly declared broker/account/trade/direction and position-unit context.
A conflicting quote cannot be reported available. Cost inclusion is an explicit
boolean, future rollover time is required and normalized R must be finite.
Unknown inclusion/date/units stays unavailable. Signed credits remain measured
credits, already-included costs stay marked, with no extra directional vote or
automatic expense application. Quotes without full declared execution context
remain explicitly quote-only; matching declared fields is not broker-fill proof.
No new provider, broker access, fitting or G.1/policy admission relaxation.
Exact release, actual source limitations and test receipts belong in the PR.

### P5 release blocker: interactive macro context contention, 2026-10-08

P5 carry PR #429 merged at `a97c3242a2aa3f05e2136daa27f9e83ef6250171`
after 3347 passing Python tests. Deploy attempt 2 passed readiness but functional
smoke timed out on AI: request trace reached `macro_context` after 173 ms and
never completed that stage within the existing 14-second transport budget.
The macro stores share the background short-horizon runtime's reentrant lock.
The interactive API now reserves these locks without waiting and reports
`MACRO_CONTEXT_STORE_BUSY` with an empty research candidate vector on contention.
Background T0 capture retains the original causal reads and clocks. No stale
macro context, synthetic observation, model, risk/cost relaxation or timeout
increase is introduced. Five regressions failed before the correction; the
51-test macro/API/orchestration profile passed. Full CI and actual release
acceptance remain required for this correction; P5 is not declared delivered.

## 2026-10-10 — Immediate eight-family views and report truthfulness

PR439/main012bc155 merges a single-call, source-bound working interpretation
path for all eight family adapters inside the existing current-LLM budget.
Actual shares/contributions and cached same-bank family ablations are visible;
historical forecasts keep separate admission. Final tree3b84f4da passed mandatory
CI38045313391:3495passed/5skipped, pinnedSQLite and real WebKit green. MainCI
38054225919 green; deploy38054471677 running, server acceptance not yet claimed.
No new broker collection, source permission, event wait or repeated fitting.

User's external NAS100 review revealed reproducible report defects, not proof
that every missing model is a broken connection. Bounded correction distinguishes
sole-admissible HOLD from comparative selection, records prior action-admission
reasons, separates workspace completeness/price authority/active experts/current
family interpretations/historical forecasts, fixes Yahoo-labelled-as-Bybit and
premature zero-LLM wording, and explicitly conditions no-slippage CVaR. It does
not manufacture live quotes, forecasts, broker costs or profit; gates unchanged.
Seven tests failed before fixes,373 affected tests and actual renderer pass.
Final review/new CI/live receipts belong in the correction PR metadata; the
original specific decision cannot be reconstructed without its report/ID.
Final review found two Important boundary defects: operational fallback HOLD
cannot be labelled admitted, and truncated candidate sets cannot imply exhaustive
rejection. Three regressions and renderer reproduced them; one bounded fix pass
requires the selected HOLD itself admitted and retains truncation across
compaction. Missing/incomplete evidence remains unclassified, not a market claim.

## 2026-10-10 — Weekend access to the saved AI review

PR440/main94191340 completed deploy38055884354 and all seven production/CI
contexts are green. New requests correctly return the explicit quote-authority
503 when a fresh broker quote is unavailable; that does not prohibit reading
the previously saved review. The existing AI modal now offers a saved-review
button for that specific failure and reads the existing /api/ai/history route.
The original text remains unchanged, with its save date and a prominent archive
warning. It is not a new calculation or current trading recommendation.

One actual callback regression failed before the bounded UI change. It now
checks the archive path, no second POST/LLM, missing/malformed history, wrong or
changed trade, replaced modal, safe text rendering and unrelated errors. Archive
view clears execution controls; quote/risk gates, journal and provider paths
remain unchanged. No new provider, model, refit or source switching. Final review,
exact-tree full CI and actual new production receipts belong in the package PR.
The one final review found a delayed older-modal position response could restore
ACK controls beside archive text. A real callback race regression failed first;
one bounded fix adds modal ownership guards before control rendering and before
issuing/handling the replaced modal's new live request. No backend gate changed.

## 2026-10-10 — Paired archived management panel

User supplied the saved NAS100 report; its old text precedes PR440 semantics
and is not rewritten. Existing ai_verdicts rows already retain the exact saved
snapshot, but history exported only text/date/model. An opt-in history projection
now reads the SAME row's bounded management decision and unified audit, preserving
captured time separately from save time. Default state/history remains light.
No current quote, new snapshot/provider calculation, registration or ACK occurs.

Both normal history and the quote-503 archive shortcut show the saved plan,
parameters, actual weights, all retained candidates, exclusions and comparisons
through the existing audit renderer. The panel is explicitly archived and contains
no execution controls. Missing/corrupt/wrong-trade context stays unavailable;
saved text remains readable. Existing trade/modal ownership guards are preserved.
Seven SQL regressions and real callback/renderer tests reproduced the missing
projection/panel before the fix. Final profile, review, exact-tree CI and actual
release receipts are recorded in this package PR; no new forecast/profit claimed.

## 2026-10-10 — Independent family admission and native archived plan

The latest supplied file is again the saved 14:51 NAS100 report with an archive
panel; its old zero weights and FULL wording do not measure current code. No
new provider call, historical search or broker-cost work is needed for this fix.
Two non-weekend defects were reproduced: one malformed optional family erased
the entire otherwise valid LLM response; the archive projected `status` while
native decisions use `execution_status`, and omitted saved instructions/parameters.

Each of the eight optional family opinions now undergoes the unchanged strict
validation independently. Invalid families cannot vote and retain an explicit
bounded rejection; valid global/other-family opinions survive both combined and
standalone transports. Actual feature/provenance/clock, dependency, total budget
and hard-risk admission remain unchanged. Malformed core scores still fail closed.
The archive shows native execution status (legacy fallback), saved instruction
and six allowlisted finite numeric action parameters, with no execution controls.

RED: eight Python regressions and the real archive renderer failed on the
accepted baseline. GREEN: the source-bound ranking regression also proves that
a bad event opinion cannot cancel an admitted macro contribution, the budget
still sums to100%, all12 candidates remain and hard CVaR still blocks the action.
Native PositionLedger HOLD/CLOSE_25 snapshots verify the archive contract.
Final independent read-only review found one Important: the standalone response
omitted captured_ts, so retained family opinions still could not vote. A mocked
real transport/ranking regression reproduced it; the response now carries the
same frozen input cutoff supplied to the provider. The regression confirms an
admitted macro changes CLOSE_25 to CLOSE_10 while the malformed event stays
excluded, and a hard-CVaR refusal still blocks CLOSE_10. No other findings.
Final affected profile340passed (one known Starlette warning); three real UI
smokes, JS syntax and diff check passed. Only the affected transport/ranking
profile was repeated after the one review fix; full mandatory CI runs remotely.
Release evidence, final review and exact-SHA acceptance belong to this package PR.
Finish line: these two verified defects and server acceptance; no new model,
proxy authority, weight optimization or future-data wait is included.

### 2026-10-11: согласованный выбор прибыли и защитной пользы

По указанию пользователя закрывается конечный пакет существующего decision path:
исправить две Expected-only проверки расширенных действий, явно учитывать
снижение хвостового риска и задействовать доступные экспертные оценки в рамках
исходного бюджета100%. План: `superpowers/plans/2026-10-11-risk-aware-unified-choice.md`.

Один benefit-контракт допускает существенное улучшение Expected либо защиту
с matched worst-seed ΔCVaR>=0.05R и нижней парной оценкой ΔExpected не хуже
существующей зоны безразличия. EXTEND_TAKE требует улучшения Expected.
Независимый источник/геометрия/reliability/hard-risk допуск не заменяется общим
банком и мнениями. В quant utility добавлена защита с существующим коэффициентом
0.35; положительный вклад ограничен зоной безразличия. Это предпочтение политики,
не дополнительная доходность, не вероятность и не доказанный оптимум.

Баллы экспертов относительно явно оценённого HOLD; sparse/null мнения сохраняются.
Стартовые40/15/15/15/15 и LLM20 не изменены, lineage/freshness/quality действуют.
Фиксированная quant шкала0.12R не зависит от экстремального постороннего кандидата.
HOLD сохраняется при улучшении суммарного балла<=0.01; это порог смены решения,
не новые брокерские расходы. Existing executed-reduction, geometry и ACK guards
защищают повторные вмешательства. В audit/UI видны критерий допуска и отдельные
вклады Expected/риска; семейные атрибуции согласованы с HOLD-relative оценкой.

20 новых поведенческих отказов наблюдены RED→GREEN; дополнительные family
attribution/compact audit и actual Node renderer также RED→GREEN. Owning profile:
282passed2.98s; no real orders/provider calls. Окончательная отметка выпуска
только после одного review, полного CI и фактических exact-SHA server receipts.
Пустые trained family models не объявляются готовыми; рабочие source-bound LLM
интерпретации сохраняют собственную роль. Нового поиска/сбора costs нет.

Один final read-only review выявил два Important: sole explicit HOLD терял
голос при нормализации, fallback терял парные bounds и подменял matched tail
разностью двух независимо худших CVaR. Оба воспроизведены RED, исправлены одним
проходом: sole-choice сохраняет raw semantics; bounds передаются в ranking,
защита использует conservative matched tail, неизвестный matched tail не
получает защитного кредита. Итоговый owning profile284passed2.92s и actual
Node audit smoke PASS. Critical/Minor нет; повторного review нет.

Первый full CI38122585179:3550passed/5skipped, два отставших consumer checks
(старый Expected-only reason whitelist и smoke contract-v1) не прошли; WebKit,
lattice и comparison green. Выпуск не разрешён на этом tree. Consumer checks
обновлены для contract-v2 и общей protective benefit проверки, без ослабления
hard-risk. Новый live-smoke regression отвергает excessive Expected loss,
недостаточный tail и защитную подмену EXTEND_TAKE; positive protective smoke
и independent LLM projection (matched bounds/basis) наблюдены RED→GREEN.
Final owning profile316passed5.56s; Node audit smoke PASS. Новый full CI только
для изменённого final tree, не повтор неизменного запуска.

### 2026-10-11: реальные входы без имитации готовности

По отдельному указанию пользователя выполнен bounded audit реальной цепочки:
`REAL_SYSTEM_AUDIT_2026-10-11.md`, план
`superpowers/plans/2026-10-11-real-input-integrity.md`.
Два воспроизведённых дефекта: demo metadata могла превратиться в допущенный
прогноз/экспертный голос; Yahoo quote time заменялось временем получения и
повторно обновлялось в feed/proxy. Guard действует на source/model/runtime/math/
expert boundaries; реальные независимые источники сохраняются. Stream декодирует
фактическое sint64-время провайдера, отклоняет missing/future/invalid quotes и
out-of-order overwrite. Native crypto proxy сохраняет исходное время.

Owning profile:825passed8.18s, после наблюдённых RED. Проверены actual cached
production HTTP и текущие опубликованные источники/математические модели.
Source bundle содержит факты, но0допущенных обученных family forecasts;
cash/CFD, CFTC и CoinbaseUSD/BinanceUSDT mappings остаются явными ограничениями.
8k reader budget на фактических выбранных записях проблему не воспроизвёл,
поэтому не менялся. Расчётный сценарий и источник фактов не объявляются
прогнозным преимуществом. Final review/CI/server receipts ещё требуются.

Один final read-only review:5Important про stripping макро-контейнеров и
registry definitions, demo snapshot, родительскую instrument matrix и потерю
независимого реестра из-за optional model matrix. Все воспроизведены14RED,
исправлены одним проходом. Final owning profile839passed7.84s; no repeated review.
Полный final-tree CI и фактические release receipts фиксируются в PR/ledger.

Первый full CI38129209714:3633passed/5skipped и2старых demo integration
expectations failed. Consumer tests обновлены: demo-модель отвергнута, бонус0,
экономические распределения и hard-risk сохраняются. Боевой допуск не ослаблен.
Changed consumer/input profile69passed7.49s; новый CI только на изменённом tree.

### 2026-10-11: исторические family-прогнозы без ожидания новых сделок

По прямому указанию пользователя реализована отдельная рыночная цель:
`HISTORICAL_FAMILY_FORECASTS_2026-10-11.md`, конечный план
`superpowers/plans/2026-10-11-historical-family-forecasts.md`.
На фактических13сериях предыдущей exact-SHA публикации обучены20сессионных/
межрыночных моделей;14сочетаний имеют пригодную историческую цель. Это не
net-action прибыль: экономика и риск действий считают существующие сценарии.
Прежняя зависимость обучения рыночного прогноза от брокерских fills/costs
устранена отдельным контрактом, а не ослаблением их проверки.
Публикация использует существующий math workflow; Yandex archive читается
read-only, raw private history не загружается в публичные artifacts.
Runtime проверяет source/model clocks, exactSHA, hash, window/lag/horizon и
делает только локальное предсказание. UI показывает forecast, общий pool weight
и точное marginal score изменение без семейства; это не аддитивная доля.
Другие6семейств не подменяются OHLC; выпуск фиксирует actual private-history
counts. Final review/CI/deploy/publication receipts будут в PR и ledger.

### 2026-10-11 — native history integration

Previous historical family release PR446 + correctionPR447 is accepted production6ca004da:20 genuine fitted session/intermarket models,15 supported combinations in the latest actual publication. No unfitted macro head counts as trained. Native G1S history was not yet consumed by that release.

The new bounded native exporter verifies immutable G1S features against the original passive source bytes and uses the original capture-record timestamp, not later materialization or export time. Existing valid official/family records can feed the same historical trainer; price-derived macro regime is not relabelled as an official macro source. The shared option.iv input is an actual configured proxy's annual IV fraction; historical target labels calibrate its physical response, while the raw Q input stays distinct from a physical probability and target quote. No raw native history is publicly uploaded.

Current review uses the same in-memory configured-chain IV contract, source hash, receipt and quality; stale/demo/wrong-proxy/malformed/after-origin input remains rejected. Joint session/intermarket/option context exceeded the previous12KB ceiling and erased all three. The bounded root32KB / combined40KB limits preserve the three real models; the overall60KB review ceiling remains unchanged.

Owning257-test profile and renderer smoke passed before final review. Actual native export counts, new trained model counts, final CI and exact-SHA delivery remain required; no claim of all eight trained families is made from tests.

Final review reproduced unavailable-chain receipt shadowing and an IV/source-clock mismatch between refreshed and cached snapshots. Fixes retain the market receipt separately and bind the native IV value, configured proxy and timestamp to one immutable V3/V2 block. V2 source_ts is read directly. Five regressions observed RED→GREEN; only the corrected final tree may be released.

PR448 accepted exactmain6efb898/tree d4dabca6. FinalCI38157348068:3706passed5skipped, pinnedSQLite/frontend/WebKit green. Deploy38158012521 attempt2 passed readiness17:37:25, functional17:39:33 and public17:39:34; isolated12 actions,0 orders/paid calls/position changes. Attempt1 had one worker-status3078.5ms response against unchanged3000ms after18fast responses; subsequent actual health and one bounded retry passed without changing limits.

Math38160568283/source38160570018/FOMC38160571550 published that sameSHA. Actual artifact11710505421:20 fitted models,13 supported combinations, finite beta and matching counters. Native export read999original records, producing999macro+537option inputs; with private archive1561observations. Nine instruments hit6MB raw transport cap. Option target datasets39–72 nonoverlapping samples: no new option models fitted. This measures the bounded export, not absence of data in the full database.

### 2026-10-11 — preserve available history within transport limits

Finite follow-up `superpowers/plans/2026-10-11-native-capture-projection.md`: verify original/passive source bytes before projecting only existing family inputs. Projection has its own digest bound to the original source hash; original source identity, IV/source-clock pairing, proxy, producer/synthetic markers and clocks remain. SQL stays read-only and existing row/byte bounds and model admission stay fixed. No current decision/risk behavior changes.

Regression reproduced148/260existing large records surviving the old6MB cap; verified projection preserves260/260with identical extracted feature/provenance output. Changed owning239tests passed. Final independent review, mandatory CI, actual expanded history fit and exact-SHA delivery remain required.

Final independent review found no Critical/Important issue. Its256KB projection-metadata boundary reproduced256062bytes from a valid256000byte original; fallback to the already-verified full original retains the existing consumer ceiling and feature output. Owning240tests passed. Trusted same-repository PR now reads actual private/native history before merge; forks are excluded, production/cache writes remain main-only and raw inputs stay outside artifacts.

PR449 premerge actual fit38161735266 exposed a second transport issue:25s read timeout erased already verified history (NATIVE_READ_FAILED0). First revision is not released. Fair32-row indexed passes now preserve verified partial history with explicit NATIVE_READ_BUDGET_EXHAUSTED/incomplete-instrument counters; original25s/row/byte limits remain. Actual SQL interrupt and early deadline regressions pass; updated owning242passed. Full changed-tree CI and actual fit required.

PR449 accepted production0ab91592/tree1ff5e664. FinalCI3720passed5skipped; actual deploy38162883193 readiness18:30:11/functional18:32:23/public18:32:25 and all7contexts green. ExactSHA math38164243133/source38164244753/FOMC38164246313 published. Actual native1599records/901option, combined2525; four instruments explicitly budget-incomplete. Artifact11711367682 verifies20actualfits/15supported/180finitecoefficients and original fit/test clocks. No new macro/option heads; missing event/orderflow/positioning/carry histories remain explicit. Native projection package closed.

Next bounded blocker: actual EDE38166500223 failed immutable evaluation registration. Measurement identity currently includes only selective/data text versions; canonical input fingerprint ignores original tie order while discovery uses that order. Preserve old records and source observations; bind new evaluations to measured implementation/runtime and canonicalize tied observation order. Same measured rerun must deduplicate, changed values under the same full identity must still fail. No source/gate/decision changes.

EDE collision reproduction: the real bounded selective engine produced different immutable evaluations for reversed tied observations although the existing dataset fingerprint was identical. Canonical observation-ID order is now used for selective/discovery measurements and audit/refit inputs. The evaluation contract also binds14declared research source hashes plus actual Python/NumPy versions. Identical implementation/input reruns deduplicate; changed calculations get distinct evaluations on the same dataset; legacy records and their hashes stay untouched. Missing source files fail closed, research gates/authority unchanged. Three behavioral regressions observedRED→GREEN; final owning profile/review/CI/actualaudit still required.

### 2026-10-12 — official macro history without waiting for new events

PR450 mergedca9699b5/treeb045b07c. FinalPRCI38177892468 andmain38178228928:3725passed5skipped,pinnedSQLite1passed,frontend/WebKitgreen. Deploy38178491970 actualreadiness22:14:34/functional22:16:50/public22:16:52UTC andall7contextsGREEN. Isolated12actions/7extended,0orders/paidcalls/positionchanges; currentprice-unavailablecontractstillexplicit, no liveLLMproof. ExactSHAmath38179788637/source38179790310/FOMC38179791843published; artifact11717139083 verifies24realtrained/14supported modelgroups and194finitecoefficients withoriginalfit/testclocks:intermarket10/7,session10/6,option4/1. FirstworkingoptionXAGdirection15m STABLE_HISTORICAL; EURUSD/USDCAD/XAUfitsunsupportedheld-out. No inventedpositiveforecast.

Userexplicitly requested begin the next global task without waiting productionEDE inventory38179852988/nativeaudit. Newfiniteplan `superpowers/plans/2026-10-12-official-macro-family-history.md`: validate already-installed official BLS/ISM public-vintage archive off-host, keepactualretrieval/sourceSHA/window, trainfixed8individualcanonicalstates viaexisting40train/10validation/purgedcalendarfolds anduntouchedfinaltest. Typedimmutablearchiveis distinctfromcapturedJSON; ordinarylive receiptpredicateanddeliveryTTL unchanged. No newsource,consensus,surprise,broker-costwork or request-timefit.

Implementationusesbounded16MBauthenticatedread withnoserverwrites/refetch. Offlineoldcopyrevalidation explicitly excludesdelivery-age enforcementonly; livevalidator remainsstrictbydefaultandrejectsambiguousmodeflags. Archiveoriginsstopatsourcewindowend;45dayfeaturefreshnessretained. ALFREDdailyvintage usesconservativenext-dayavailability anddoesnotinventexactpublicationtime. Missingarchiveis explicit andunaffectedfamiliescontinue. Currentruntime rejectsrehashedfalsearchivalprovenance.

Owning130tests passed8.35s; originalpublication/latefetch/hashguards,realfixturefit,nonoverlap/releasepurging,futurebarinvariance,constant-statefalsemodelrejection,CLIpartialfailure/read-onlytransport andliveTTL arecovered. Thisislocalimplementationevidence,notactualnewmacrofitcount. Onefinalindependentreview,finalCI,actualhistoricalfit andauthorizedrelease remain.

Macro archive final review: three reproduced defects corrected before release. Feature/horizon selection is now frozen on pretest validation, unavailable final test cannot pick a runner-up. Optional SSH and malformed official-source structures preserve unrelated training. Changed owning profile135passed9.41s; mandatory CI and actual production macro-model counts remain pending.

### 2026-10-12 — official macro historical path and existing price continuity

MacroPR451 finalCI38183728159:3755passed5skipped1existingwarning, pinnedSQLite/WebKit and all six owning PR workflows green. Tested tree d2f7ecc4; merged exactmain db201df7. Trusted-PR math38183728186/artifact11719130682 reads2736native rows/1557option,4318combined observations and existing official archive1834689bytes/sourceca9699b5. Actual24trained/14supported, zero new macro fits: canonical archive contains zero CPI/NFP feature releases and only2manufacturing+2services ISM releases, insufficient causal folds. That is a concrete source/history limit, not eight functioning trained experts. Deploy and new exact-SHA publication receipts remain pending.

Next finite price-continuity task preserves actual verified older Yahoo seed/cache history during runner refresh and reads at most8 existing same-provider/ticker/interval/semantics historical snapshots. Original byte hashes and sourcecreated clocks retained; conflicting older OHLC snapshot excluded, partial bars excluded, gaps preserved;120day/20k limits and read-only SQL remain. Other providers/crypto mappings and all model admission gates unchanged. Local owning201passed10.74s; final review, mandatory CI and actual expanded-history fit remain required.

MacroPR451 delivered exactdb201df7: deploy38184307447 readiness23:43:09UTC/functional23:44:55/public accepted/all7requiredcontexts green. Isolated12actions/7extended,0orders/paidcalls/realpositionmutations; current authoritative-price-unavailable contract remains explicit. Actualmath38185442572/artifact11718894513:20trained/13supported,1871originalnative/1063option inputs, four budget-incomplete instruments,0macrofits. This actual publication replaces the premerge24/14 count; fewer exported option samples are not evidence that earlier fitted coefficients were fake. EDE38187399855 ondb201 succeeds;0strictdiscoverypromotions and2EARLY_CONTEXT transition signals. Earlierca969 audit stopped on correct SHA mismatch after the next release, not immutable-evaluation error.

HistoryPR452 first tree2113ee1b passed3779tests/pinnedSQLite/WebKit and realfit24trained/15supported, NAS1006396bars vs current4680. It is not released: final review reproduced five data-integrity/provenance defects; one fix pass adds canonical semantic checks, original receipt completion, flat bounded ancestry, optional gzip isolation and pre-normalization synthetic-marker rejection. Final local214passed21.79s; exact final CI/realfit/deploy pending. Missing CPI/NFP and sparse ISM history remain separate from price-history depth.

## 2026-10-12: fitted-model continuity and worker recovery — release pending

Two bounded corrections address immediate functionality. Existing genuine compatible family fits now survive insufficient new training inputs, preserving their original model/hash/fit/test/training clocks. A newly trained result, including negative OOS, always wins. Current source freshness and runtime admission remain mandatory; new-fit and retained-fit counters are separate. Model-only optional publication/cache reads are bounded8MB and main-only cache writes; malformed or recursive optional JSON cannot abort fresh work. Actual offline replay of existing PR452 price bars without native features:20fresh+4unchanged original option fits=24total/15historically supported; this is offline evidence.

The server deploy for c302cb9f delivered the revision, but its first research core did not complete the12minute acceptance window; that release is not fully accepted. Core now fetches original source JSON one row at a time from compact metadata, limits accumulated payload to16MiB and applies a60second budget between materialized rows, preserving the attempted-source watermark. A single indivisible row and SQL execution are not hard-timed. Resolution avoids unused frozen payload copies. Whole-history champion aggregation is a separate low-priority maintenance phase; lock-free stage diagnostics expose the operation in progress. Acceptance timeouts, evidence gates and execution authority remain unchanged.

Local verification:232model/source tests and60worker/research tests passed. Independent final reviews: model block one Important recursiveJSON failure reproduced with3RED→GREEN regressions; worker block no findings,29additional focused checks and mixed-eligibility/populated-cohort checks passed. Required full final CI, actual trusted fit/cache receipts, exact-SHA server acceptance and publication are still pending. These changes do not supply missing CPI/NFP release history, licensed pre-event consensus or unsupported flow/position/carry forecasts; no fake models, zero-as-data or new observed profit are claimed.

### 2026-10-13 — A→B→C runtime correction; exact release pending

Baseline26c9e437 restored. Both normal and strict snapshot compaction had removed native provider timestamp/numeric input clock; preflight also compared the quote with late builder completion. These clocks now survive and original evidence clocks remain causal. Cached materialized reviews have a bounded actual-quote/common-bank refresh before provider work, with physical recorded stop/take/BE and unchanged risk/cost/source gates. Live price, barriers, selected parameters and expert expiry are rechecked before any decision registration; no empirical bank is shifted and no order/fill is created.

The existing independent structured LLM is attempted even when primary prose falls back or has a provider RuntimeError. Genuine model identity/scores remain separate from the locally rendered prose. Programming errors remain visible. API/UI labels distinguish prose fallback from unavailable structured LLM; a saved structured plan remains read-only even when prose is absent.

## 2026-10-25 — Verified continuation after Argon handoff

PR520/mainf29bfa7 passed both exact-tree CI runs:4812passed5skipped13subtests,
pinnedSQLite/WebKit/acceptance green. Actual deploy40176150355 delivered and
passed readiness but stopped at strict macro vintage validation; smoke/public
and downstream research were skipped. It is not a fully accepted release.
Read-only source diagnostic40177231958: ALFRED queried25Oct returns dated24Oct
columns; FRED returns its current undated series. The finite correction keeps
the ALFRED response rejected and uses the existing official FRED fallback after
semantic parser failure, retaining the rejection URL/hash/reason. No historical
availability is inferred.44owning macrotests passed after actual RED→GREEN;
real off-host bundle build, final CI and accepted release remain required.

Plan: `superpowers/plans/2026-10-25-verified-research-continuation.md`.
Baseline main `a2110bc41326730274b041bbcde78a6b5f931d6c`; no subsequent PR
was present when continuation began. Deployed macro transport succeeds, but
the report's 10-instrument/17-model/active macro-event numbers do not match
the exact-SHA artifact:13configured instruments,25fitted/19historically
supported family models (intermarket10/7, session10/8, option5/4), zero new
macro/event/flow/position/carry fits. Historical support is not a current vote.

Local correction preserves real prestart integrity proof only while DB/WAL/
journal identity remains unchanged, retaining original check time and scope.
Changed source and cached-schema WAL changes force the real check. Official
Federal Reserve fallback now carries separate CPI/NFP URLs and seven response
receipts; current provenance is separate from immutable first-seen metadata.
Re-fetching equal numeric facts cannot create a new canonical release merely
because transport/deployment metadata changed. Mismatched vintage is rejected.

The repeated production EDE failure40167989097 is reproduced at SQLite's old
catalog page limit, not established as physical VPS exhaustion. Read-only
catalog observation40174509315 confirms19,858,247,680B old bound versus current
18,562,621,440B hot input. Current hot+cold hydration receives a bounded current
image allowance under the unchanged25GiB global cap; original catalog pin,
typed roots, exact retired rowids and current hot outcomes remain required.
Two real-SQLite regressions observedRED→GREEN; union/prepare34tests pass.

Integrated owning profile339passed, with the known unrelated Python3.12/
SQLite3.53 sparse-WAL source-signature failure also reproduced on the old
worktree. No integrity guard was weakened to suppress it. Final independent
review, mandatory Python3.11 CI and actual exact-SHA production chain remain
required. No new live-provider/active-weight/profit claim is made from tests.

## 2026-10-24 — Independent release publications during BLS outage

Production continuation: PR516 merged as `8db572c16e337cb5e7d2e962740440879f977c62`
(tree `71aad35c2395c81352ab801a8f0a365c4cb4c772`); main CI40113753320
passed and deploy40114079332 started. These are not final production acceptance.
The preceding d2222a readiness recovered without another restart, but official
BLS CPI/NFP acquisition repeatedly returned HTTP503. The old deploy ordering
therefore skipped unrelated mathematical, source-family and FOMC publications.

Move the unchanged exact-SHA dispatch shells immediately after readiness and
before macro acquisition. Child publishers retain their existing generation,
authority and integrity checks. Macro transport, functional smoke, public HTTP
and post-research acceptance remain required for complete release admission;
dispatch success alone never establishes delivered or usable models.

Actual workflow-shell regression against the old ordering failed with zero
dispatches at the macro failure boundary; the updated ordering requests all
three independent workflows while a readiness failure requests none. Owning
profile:32passed2.81s. Final mandatory CI and exact-SHA delivery remain pending.
This infrastructure fix does not establish eight ready families, a current
LLM contribution, a completed production EDE chain or bounded SQLite growth.

Actual published artifact38320486597/11779132085:25fitted/17historically supported groups; all25model hash/contracts validated. Runtime family matching keeps original input/forecast origin; shorter direction heads are limited current stances inside a longer economic comparison, never terminal-return models. Movement→time/target still matches horizon; forecast expiry is separate from source TTL and mixed-source pooling preserves absolute expiration.104cells documented in UNIFIED_EDGE_COVERAGE_2026-10-13.json/.md. Missing CPI/NFP/causal event/flow/position/carry history and unvalidated crypto transfer remain explicit; full eight-family acceptance is partly open.

One final reviewer:2Important findings fixed with behavioral RED→GREEN,0Critical/deferred minors. Final owning173passed7.36s; earlier expanded198passed. Frontend archive/decision/unified audit smokes PASS. Python3.12/SQLite3.53 local full run had the unchanged sparse WAL file-signature failure; no storage safety check weakened. Required Python3.11/full-WebKit exact-tree CI is pending. Code treeeb61d3c4 uploaded as940d30eb via connector and matched local Git tree. One32-review frozen comparison on that code:0rejected/0paidcalls/0productionwrites; actual4paired distinct trades remain too small to establish optimal budgets or profit. No active trade at bounded production reads, so real current provider participation/production contributions remain unobserved.

### 2026-12-14 — event and Treasury inputs

Baseline PR #589 (`5d240dffdda8cbb3b9dc7f6d1582d35b29624fb9`).
On NAS100 the installed event trainer had 22 nonoverlapping labels out of the
required 180. The 12:40 UTC snapshot had three forecasts and no qualified
preferences. Option inputs and current Treasury data remained unavailable.

The reference-chart trainer can recover publication times from the pinned
CPI and employment receipts and committed ISM history. It preserves receipt
times, purges shared releases and leaves numeric vintages and the live adapter
unchanged. A dated publication in the verified bundle takes precedence.
The 180-label minimum and held-out admission still apply. The ISM endpoint
reads committed WAL state. Treasury carry and macro forecasts expire with
their original source. Local profile passed 504 tests. Use EVENT_TRAINING_COVERAGE
on the runner and the installed snapshot for actual coverage after release.

PR #590 first preview (`5196623e9c332da79b7a92fd5dd2a6d0ff167dcd`, run
49289031660) measured 150/180 NAS100 labels including 128 recovered from
receipts. Native quarter-hour charts reach further back for the same symbols.
When the five-minute grid is short, evaluate a single native quarter-hour grid
for event training only. Require matching closes, remove conflicts, forbid
interpolation and select by coverage before scoring. The runtime keeps the
original five-minute forecast reference and execution quotes. The local
transport, family and grid tests passed 133 checks. Live promotion is separate.

### 2026-12-14 — frozen expert snapshot size

PR #590 shipped as `34b3b429a9ac3d4c1685997d63afe6c9d54e580c`.
Deployment 49307551227 passed. Model refresh 49313804636 verified 90 installed
models with 44 historically supported and 194 NAS100 event labels. The
subsequent live consumption check failed. The materializer repeatedly reported
a snapshot over its hard byte limit while freezing expert inputs.

Reproduced the exception with bounded individual roots. Add lossless frozen
fact transport after normal compaction, preserve scored inputs and the 60 kB
ceiling. Profile passed 497 tests including the overflow and corrupt transport
cases. Check the actual live consumption receipt after the next deploy.

PR #591 review reproduced post-capture clock acceptance inside compressed
roots. Canonicalization now checks the decoded view and still hashes the
original wire bytes. Both independent provider projections also use decoded
facts before masking. Local validation passed 250 timestamp and decision
tests and 116 provider and transport tests (overlapping suites).

### 2026-12-15 — configured crypto training window

Run 49319003452 retained BTCUSDT, ETHUSDT and SOLUSDT through 2026-10-25
despite a December cutoff. Reproduced the dense stale cache shortcut and
checked the rolling slice against the actual artifact. Require current
UTC coverage from the verified bars, trim flow on identical endpoints and
preserve original clocks on retrieval failure. Use the first closed monthly
file for long windows to leave request budget for event and driver history.
Local profile passed 172 checks. Confirm the three actual final bar clocks,
model counts and live consumption on the release.

### 2026-12-15 — lagged open interest for crypto positioning

Base 8039502 (PR #591). Its preview 49614703366 restored 17059 aligned
five-minute bars and trade observations per Binance symbol through Dec 15
00:00 UTC. Validated 90 family models, 45 with historical support. This
preview does not establish production runtime readiness.

For BTCUSD, ETHUSD and SOLUSD, compare observed Binance USD-M futures
open-interest changes against subsequent configured spot returns. Use
the 5m and 15m log changes ending 10m before the completed forecast bar.
The archive does not establish historical first-receipt times. Preserve real
retrieval times, checksums and immutable daily identities. No inference of
broker positions, execution prices or dealer inventory. A current, correctly
keyed receipt and the existing model gates remain mandatory at inference.
Daily archive reads are confined to the worker and remaining source budget.

Cross-checked 288/288 USD-M open-interest levels per symbol for Dec 13
against openInterestHist. Offline replay of verified Dec 9–13 archives on
the preview's spot data produced 479 non-overlapping labels per asset.
Only BTC movement had held-out support on this slice. These observations
are independent of the final release check. Local profile passed 1550 tests.

PR #592 preview 49616805121 collected six complete open-interest days for
each symbol. It fitted 574 labels per asset. None of the three positioning
models met held-out support on this window. This supersedes the five-day
development result for interpreting that preview.

The same branch adds a separate option response for the existing Deribit
BTC and ETH volatility indices. The feature is the last observed completed
minute close at a five-minute lag plus its 15-minute change. It is not a
raw chain, a physical probability or a substitute for missing SOL data.
Reject wrong currency, changed receipt, missing endpoints and stale input.
Local readback from 8 pages per currency produced 478 non-overlapping labels
for each asset. The actual published inventory and provider checks remain
the release criteria.

Two PR previews had identical six-day interest files but different rolling
spot prefixes. The previous index offset shifted the non-overlapping labels.
Anchor both new derivative families to exact UTC multiples of each horizon
before scoring. A regression first failed on removal of one irrelevant old
spot bar. Replaying all five panels with records from previews 49616805121
and 49619967227 produced identical label hashes and fitted heads on each
prefix. Fixed scheduling is not independent out-of-sample confirmation.
