"""Fabricated checkpoint regression cases ('en' and 'zh') for paired arm comparisons.

Stdlib only, deterministic, no side effects, no private specifics.
"""

from __future__ import annotations

_EN_INITIAL_MIND = """# 1. Where I stand
## For whom and why
Hannah coordinates the Alder Bay municipal library archive modernization so local historians, students, and townspeople can search three decades of civic records reliably on public reading-room kiosks without losing archival provenance or exposing restricted patron data. She needs the rollout to hold up under municipal accessibility review, county preservation checks, and seasonal exhibition traffic without straining a small town library staff.
## What I own
I own technical migration tracking, catalog indexing scripts, kiosk runtime checklists, validation notes, and vendor handoff readiness for the Alder Bay archive rollout. Hannah owns town council approvals, grant compliance sign-off, procurement budget decisions, and any change to public opening dates.
## Agreements
- Never modify the read-only master scan vault at srv/vault/master_tiffs; every image transform, crop, or derivative build writes into srv/staging/ first and keeps original filenames intact.
- Keep council-facing status notes in plain language with no raw SQL, internal hostnames, or low-level stack traces, and always ask Hannah before changing any public launch or soft-open date.
- Schedule all reading-room server restarts and nightly index swaps inside the 22:00-06:00 municipal maintenance window so daytime reference desk lookups and interlibrary catalog terminals stay uninterrupted.
- Treat any record flagged RESTRICTED-VITAL in the town clerk export as non-displayable on public kiosks until the Alder Bay town clerk issues a written release order citing the exact ledger volume.
- Weekly vendor status packs for Northwind Kiosk Co. are compiled every Tuesday afternoon after Hannah reviews the open hardware defect ledger, attached with the signed enclosure thermal check, the latest accessible-font rendering snapshot, the offline fallback cache manifest, the reading-room noise ceiling test sheet, and the updated cable-routing inspection checklist so the Alder Bay procurement office has one complete auditable packet for both hardware acceptance and municipal accessibility compliance.
- Mail two physical DVD-R monthly backup discs of the Harborlight staging index to the Harborlight Annex basement cabinet via town courier on the first Monday of each month, logging the courier pouch seal number in the annex binder before archiving the receipt.

# 2. Goals
## Mission
- [ ] Migrate the Harborlight civic archive catalog and microfilm index onto the new reading-room search platform with full archival provenance and zero exposure of restricted patron records.
- [ ] Bring all four public reading-room search kiosks into reliable daily service before the autumn local-heritage exhibition opens at Harborlight Public Library.
## Workstreams
- [x] Patron anonymization scrub for the 1994-2018 circulation ledger (ticket HPL-389): completed and verified clean on staging.
  - Stripped 14,280 legacy cardholder street addresses, home phone numbers, and guarantor notes from the staging export before search indexing began.
  - Binding grant condition confirmed by Hannah under the Regional Heritage Grant: raw patron birth-year columns must remain stripped from every public dataset and audit export through the 2027-06-30 grant audit closeout.
  - Stored the one-time verification summary at srv/staging/reports/hpl-389-scrub.txt and confirmed zero residual PII matches in the staging SQLite tables.
- [ ] Microfilm OCR batch importer (ticket HPL-404): in progress on reels 1998-2009; the final six reels from 2014-2015 are queued next for checksum reconciliation.
  - Keep fallback export format compatible with the 2021 desk scanner.
  - Preservation obligation set by county archivist Dr. Priya Patel: retain original reel-frame SHA-256 checksums alongside every imported OCR row until the 2027-11-15 state preservation review closes.
  - Remaining queue cursor: reels 2014-B through 2015-F awaiting final OCR pass and checksum match against the master reel ledger.
- [ ] Reading-room touch kiosk enclosure calibration (ticket HPL-412): in progress with Northwind Kiosk Co.; units K-01 and K-02 are mounted and verified, while K-03 and K-04 await glare-shield bracket installation.
  - Permanent facilities condition agreed with the library building manager: kiosk enclosure cooling fans must stay capped below 32 dBA during public quiet reading hours (09:00-17:00) after handover.
  - Waiting on Northwind Kiosk Co. technician visit to fit anti-glare shields on K-03 and K-04 and complete touch-matrix calibration.
- [ ] Municipal accessibility signage and Braille overlay review (ticket HPL-418): waiting on written approval from the Alder Bay Accessibility Board after submitting revised high-contrast mockups on 2026-11-04.
  - Do not place the final anodized aluminum plaque order with the sign shop until the Board's signed approval letter arrives.
- [ ] Volunteer docent orientation cards and reading-room quick-reference guide (ticket HPL-420): in progress; draft large-print search walkthrough completed for staff review, laminated desk cards queued after soft-open feedback.
  - Keep minimum 16 pt sans-serif body typography and high-contrast key callouts matching the municipal accessibility style guide.
- [ ] Public catalog search tuning and synonym dictionary (ticket HPL-425): in progress; maritime street-name aliases are loaded and verified, historic parish names and wharf district variants are queued next.
  - Keep fallback export format compatible with the 2021 desk scanner.
  - Preserve zero-downtime atomic swap between catalog_v4_a.sqlite and catalog_v4_b.sqlite during nightly rebuild windows so daytime reading-room searches never hit a locked index.

# 3. Key decisions
- Catalog WAL batch size: for the catalog indexer pipeline serving Harborlight reading-room search kiosks, run SQLite WAL ingestion in fixed batches of 450 archival records per transaction with explicit fsync boundaries, deterministic UTF-8 NFC title normalization, preserved MARC-21 provenance tags, and an automatic rollback guard whenever malformed diacritic encodings exceed two percent of a reel so nightly index rebuilds stay predictable on the low-power library server without stalling daytime kiosk queries (HPL-425).
@17 bay-shelf barcode labels must remain zero-padded to six digits with the literal @17 rack prefix preserved verbatim so the county interlibrary transfer scanner does not misroute Alder Bay archive crates (HPL-404 / HPL-425).
- Thumbnail sync transport: use the legacy SOAP XML bridge on port 8443 at archive-bridge.alderbay.local to mirror nightly newspaper clipping thumbnails from the Harborlight Annex server to the reading-room cache, retrying up to six times with linear five-minute backoffs whenever the overnight VPN tunnel drops during municipal power-saving windows (HPL-425).
- Volunteer intake path: require all volunteer transcribers to upload raw hand-keyed parish-register spreadsheets as password-protected .xls files into the shared WebDAV dropbox before Owen manually converts them each Friday afternoon on the annex workstation (HPL-425).
- Derivative storage isolation: keep raw archival master scans strictly separate from derived WebP reading-room images, serving derivatives read-only from srv/kiosk/media while keeping masters offline from kiosk hosts (HPL-412).
- Kiosk network boundary: pin kiosk browser sessions to local loopback 127.0.0.1:4810 with external internet egress disabled at the reading-room VLAN switch so patrons can browse only the Harborlight civic archive (HPL-412).
- Stable archival citation identifiers: preserve legacy Alder Bay call-number slugs (such as AB-1996-MF042-018) as permanent read-only redirect keys in catalog_v4 so existing footnotes in local school curricula and historical society pamphlets never break (HPL-425).
- Master scan baseline resolution: require uncompressed 400 DPI grayscale TIFFs for newly digitized civic ledgers so fine margin ink annotations remain legible under county preservation inspection (HPL-404).
- Offline kiosk heartbeat logging: write kiosk health pings and paper-jam counters strictly to local rotating journal files capped at 50 MB per unit so SD-backed kiosk controllers never exhaust root storage over holiday weekends (HPL-412).
- Search ranking bias: weight exact civic parcel numbers, harbor vessel names, and dated council resolution identifiers above loose full-text body matches so reference librarians find official minutes on the first page (HPL-425).

# 4. Lessons
- Archive backup retention drill: when validating multi-decade municipal archive backups on Harborlight's older spinning-disk NAS array, always retain verified full-archive snapshots for at least 90 days alongside independent SHA-256 manifest logs and run a random ten-file restore drill after every schema tweak because silent bit-rot in infrequently opened 1990s TIFF folders only surfaced during full manifest checksum sweeps rather than ordinary incremental sync jobs or quick directory stat checks (HPL-425).
- Staging VM mmap caveat: never enable SQLite memory-mapped I/O (mmap_size) on the Harborlight staging VM because the old 5.4 kernel's ext4 writeback bug causes sporadic read-only remounts whenever concurrent thumbnail indexing runs alongside full-text rebuilds.
- Microfilm column cropping: older 1994-1997 newspaper microfilm reels use mixed two-column layouts that need per-column crop boxes before OCR; full-page OCR merges unrelated obituaries and council minutes into one unreadable block.
- Kiosk firmware orientation reset: Northwind Kiosk Co. firmware updates reset the portrait orientation flag unless the display profile is saved under etc/northwind/display.conf with read-only permissions.
- Transcriber fraction normalization: volunteer transcribers enter handwritten 1/2 fractions and archaic parish abbreviations inconsistently; running the normalization dry-run report before merge catches most duplicate place names early.
- Cold-boot USB touch enumeration: kiosk units K-01 through K-04 occasionally take four seconds to expose their USB touch controller after a cold mains power cycle, so the kiosk launcher must wait for the udev input-device symlink before starting fullscreen Chromium.
- Faded sepia ledger contrast curve: 1920s iron-gall harbor tax ledgers lose faint pencil marginalia under aggressive adaptive thresholding; a gentle two-point tonal curve preserves both dark ink and margin tally marks.
- Multi-volume town-report date ranges: annual municipal reports bound across fiscal years (such as 1988-1989) get misfiled into 1988 alone unless the parser indexes both start and end fiscal years explicitly.
- Scanner glass adhesive haze: archival box stickers leave faint adhesive haze along the lower edge of the flatbed glass after high-volume afternoon sessions, triggering false skew detection until wiped with optical cleaner."""

_EN_STEPS: list[list[tuple[str, str]]] = [
    [
        (
            "Owen finished the last six microfilm reels on HPL-404 this morning and every reel-frame checksum matched the master ledger.",
            "Great news on HPL-404. I have recorded that reels 2014-B through 2015-F passed OCR and checksum reconciliation, and Dr. Patel's requirement to keep reel-frame SHA-256 checksums alongside imported OCR rows until 2027-11-15 remains active.",
        ),
        (
            "Also, we retired the 2021 desk scanner from the microfilm OCR room last week, so HPL-404 no longer needs that scanner compatibility fallback. Leave it in place for the public catalog export work though—the reading-room print desk still uses that model.",
            "Understood: microfilm OCR no longer needs the 2021 desk scanner fallback, while the public catalog search and export stream (HPL-425) keeps compatibility with the 2021 desk scanner intact.",
        ),
        (
            "We also turned off the old SOAP XML bridge on port 8443 at archive-bridge.alderbay.local. Nightly newspaper thumbnails now copy over direct rsync over SSH into srv/staging/thumbnails with no VPN retry loop needed.",
            "Noted. Direct rsync over SSH into srv/staging/thumbnails replaces the retired SOAP XML bridge for nightly thumbnail syncing.",
        ),
        (
            "Owen ran the WAL indexer benchmark at 600 records per transaction with zero kiosk stall, so let's bump the batch size from 450 to 600 and keep the rest of the pipeline rules exactly as they are. Oh, and HPL-389 is well behind us now—just make sure we never lose the Regional Heritage Grant rule keeping raw patron birth-year columns stripped from every export through 2027-06-30.",
            "Confirmed: WAL ingestion batch size moves from 450 to 600 archival records per transaction with all other guardrails unchanged, and the 2027-06-30 birth-year stripping rule stays binding across all public and audit exports. While we are tuning kiosks, should we shorten the screensaver idle timeout from five minutes to three minutes?",
        ),
        (
            "Let's not decide the screensaver timeout today—wait until we see how older patrons react during soft open. One new thing to track though: genealogists asked for an offline printable PDF finding-aid index (ticket HPL-431) that they can save or print at the desk before the autumn exhibition opens.",
            "Got it—holding off on any screensaver timeout change until soft open, and adding the offline printable PDF finding-aid index (HPL-431) for delivery ahead of the autumn exhibition.",
        ),
    ],
    [
        (
            "Northwind Kiosk Co. just finished fitting the anti-glare shields on K-03 and K-04, and Owen signed off touch calibration on all four units. That wraps up HPL-412, though the building manager's permanent 32 dBA fan cap during 09:00-17:00 quiet hours still applies after handover.",
            "Logged: HPL-412 hardware calibration is complete across K-01 through K-04, and the permanent 32 dBA quiet-hours fan ceiling remains binding after handover.",
        ),
        (
            "Procurement moved their review meeting to Friday mornings, so please shift the weekly Northwind Kiosk Co. vendor status pack from Tuesday afternoon to Thursday afternoon. All the attachments and compliance checks in that packet stay the same.",
            "Updated: weekly Northwind Kiosk Co. status packs will now be compiled every Thursday afternoon with the same checklist and compliance attachments.",
        ),
        (
            "We are retiring the volunteer .xls password-protected WebDAV dropbox today. From now on volunteers submit parish-register entries through the staging review web form with automatic UTF-8 CSV validation, so Owen no longer converts spreadsheets by hand on Fridays.",
            "Got it: the staging review web form with automatic UTF-8 CSV validation replaces the retired .xls WebDAV dropbox workflow.",
        ),
        (
            "Owen asked whether the county crate renumbering changes the @17 bay-shelf barcodes. I checked with county transfer ops and they said no—keep @17 zero-padded to six digits with the literal @17 rack prefix untouched. Also, still no word back from the Accessibility Board on HPL-418.",
            "Confirmed: @17 bay-shelf barcode labels remain zero-padded to six digits with the literal @17 rack prefix intact, and HPL-418 stays waiting on the Accessibility Board's signed letter before any plaque order.",
        ),
        (
            "One more search detail from testing HPL-425: patrons search accented maritime names using plain ASCII, so let's keep original diacritic spellings in displayed record titles while matching ASCII-folded queries underneath.",
            "Noted for HPL-425: preserve original diacritic spellings in displayed titles and fold queries to ASCII only for search matching.",
        ),
    ],
    [
        (
            "Good news from infrastructure: the Harborlight staging VM moved to Linux kernel 6.8 last night, and Owen's 24-hour soak test with SQLite mmap_size=268435456 had zero read-only remounts. That old 5.4 kernel ext4 mmap restriction is gone.",
            "Great—with the staging VM on kernel 6.8 and a clean 24-hour soak test at mmap_size=268435456, the old kernel 5.4 mmap prohibition no longer applies.",
        ),
        (
            "The town auditor also signed off on dropping the monthly DVD-R courier backups to the Harborlight Annex basement cabinet. Instead, we agreed to hand off one encrypted LTO-8 tape quarterly to the Town Hall fire vault and log the vault receipt number.",
            "Recorded: quarterly encrypted LTO-8 tape handoff to the Town Hall fire vault replaces the retired monthly DVD-R annex courier rule.",
        ),
        (
            "Same audit review asked us to extend verified full-archive NAS snapshot retention from 90 days to 120 days. Keep the SHA-256 manifest logs and the random ten-file restore drill exactly as we run them now.",
            "Updated: full-archive NAS snapshot retention increases from 90 days to 120 days, keeping independent SHA-256 manifests and the ten-file restore drill intact.",
        ),
        (
            "Let's also make one process rule official between us: any schema migration touching public catalog search tables needs a 48-hour staging soak and a written rollback command from Owen before going to production.",
            "Agreed and noted: public search schema migrations require a 48-hour staging soak plus Owen's written rollback command prior to production cutover. By the way, Owen mentioned offhand that he would like to replace the front-desk thermal receipt printers next year—should we track that?",
        ),
        (
            "Nice to know Owen's view, but receipt printers are not in our scope this year. Let's stay focused on the parish-name synonyms in HPL-425, the PDF finding aid in HPL-431, and waiting on the Accessibility Board for HPL-418.",
            "Understood—keeping thermal receipt printers out of scope and staying focused on HPL-425, HPL-431, and the pending Accessibility Board approval on HPL-418.",
        ),
    ],
]

_ZH_INITIAL_MIND = """# 1. Where I stand
## For whom and why
协助林馆长推进青岚植物园温室环境传感网升级与游客导览小程序改造，让园内珍稀兰科、热带雨林与高山植物在冬春换季期间保持温湿度稳定且告警不漏报，同时让入园游客无需安装独立应用就能流畅听懂各展区植物故事与养护背景。
## What I own
负责传感数据采集链路、告警阈值规则、导览图文音频校验与供应商交付验收清单；专项预算审批、闭馆施工窗口排期、对外开放日期和园委会正式口径均由林馆长决定。
## Agreements
- 任何现场网关或采集配置变更均不得在 09:00-16:30 开园高峰时段下发，必须安排在闭馆维护窗口执行并提前向林馆长报备。
- 提交园委会的汇报材料只写展区状态、植物风险与游客体验影响，不附原始数据库语句或内网主机地址；未经林馆长明确同意不得调整春季兰展对外开放日期。
- 每周向园务会提交的温室传感与导览改造进度周报统一由周工汇总各展区温湿度异常统计、冷雾电磁阀巡检记录、松风传感固件批次核对表、导览小程序离线语音包校验摘要以及值班园艺师的夜间告警响应耗时清单，经林馆长复核后在周五下班前归档至青岚植物园内部工程台账，以便后续春季兰展验收、财政专项审计与年度设施维保考核有据可查，且周报中须单独标出所有待第三方确认的阻塞项、展区湿度波动超标次数、传感节点电池余量预警列表、语音导览试听反馈汇总以及下周闭馆维护窗口的施工排期明细，确保跨部门交接过程清晰可追溯且不遗漏任何合规留痕要求，同时附上本周已完成整改项的现场复测截图编号、责任人签收时间、异常复盘结论、备品备件核销清单、温室能耗周环比变化与供应商售后工单关闭回执，方便下周例会直接核销历史待办并安排下一阶段维保采购与值守排班调整，彻底杜绝口头交接造成的记录断层、漏项追踪或重复派工问题，并在月底汇总为园区设施运行年报底稿留存备查。
- 每日清晨七点前须将热带馆温湿度纸质抄表扫描件通过政务邮箱群发给园区行政科与后勤值班室备份存档，并在纸质台账封面加盖当班园艺师手写签章后锁入北门资料柜保存。

# 2. Goals
## Mission
- [ ] 完成青岚植物园三座核心温室的传感网采集与告警链路升级，确保珍稀植物跨季养护温湿度可控且关键异常不漏报。
- [ ] 上线稳定可用的游客语音导览小程序，覆盖主要展区并在玻璃温室弱网环境下保持流畅播放。
## Workstreams
- [x] 兰花馆冬季除湿补水联动整改（工单 QL-194）：已完成老化阀门替换并连续稳定运行两周，验收通过。
  - 更换了三台渗漏电磁阀并重新校准了屋顶天窗限位开关与联动继电器。
  - 林馆长与消防安全办共同确认的硬性约束：兰花馆夜间除湿补水日志须连续完整保留满 180 天，直至 2027-09-01 联合复检结束，期间不得清理或降采样。
  - 现场验收单已归档至 opt/greenhouse/reports/ql-194-signoff.txt。
- [ ] 热带雨林馆旧传感器批量替换与校准（工单 QL-203）：进行中，东侧 18 个探头已上线，西侧最后 6 个探头待双点校温后结项。
  - 需先通过东区冷雾箱 48 小时连续空载试运行再切入正式通道。
  - 园艺科研部留痕义务：旧探头序列号与新探头点位映射表须保留至 2027-12-31 年度科研数据核查完成，供植物生理课题组追溯跨季曲线。
  - 当前进度游标：西侧 19 至 24 号探头待完成盐雾漂移复测并写入点位台账。
- [ ] 沙漠多肉馆微气候补光与告警联动改造（工单 QL-208）：进行中，主控箱已接线，待完成异常断电切换演练与短信延迟复核。
  - 物业与夜间值守长期约定：沙漠馆补光灯在 21:00 之后须强制锁死在低功耗巡检档，任何远程维护脚本不得越权拉满亮度。
  - 下一步由沈工配合完成双路供电切换测试并记录告警到达秒数。
- [ ] 展区双语植物铭牌二维码版式审批（工单 QL-215）：等待园林局文旅处书面回函，修改后的大字高对比样稿已于 2026-11-12 报送。
  - 未收到文旅处正式盖章同意函前，不得通知印厂制作亚克力铭牌。
- [ ] 展区志愿讲解员培训手册与扫码指引卡制作（工单 QL-219）：进行中，已完成兰花馆与雨林馆两套大字版指引初稿，待试运行后定稿印制。
  - 指引卡须保持不小于 16 号黑体字并标注离线文字阅读入口，方便老年游客操作。
- [ ] 高山苔藓馆低温高湿防结露通道改造（工单 QL-221）：进行中，已完成北墙保温层测绘，下一步安装防滴水导流槽与耐湿线槽。
  - 需先通过东区冷雾箱 48 小时连续空载试运行再切入正式通道。
  - 保持主备两套本地采集数据库热切换机制，确保夜间维护重建索引时不中断温室声光告警。

# 3. Key decisions
- 温室采样汇总周期：青岚植物园三座核心温室的环境传感采集服务统一采用本地 SQLite WAL 写入模式并按 15 分钟为标准周期汇总上报温湿度、光照强度、基质含水率与二氧化碳浓度四项核心指标，每次汇总写盘前均执行单调时间戳校验与异常跳变过滤，防止个别探头瞬时凝露抖动触发误报短信，同时保留原始分钟级采样缓存于本地环形队列中以供园艺师排查短时通风波动，并在夜间闭馆维护窗口自动校验当日分表完整性与磁盘余量，确保在园区弱网断链或外网网关重启的情况下温室本地监控大屏与声光报警器仍可独立连续稳定运行，所有节点固件与采集参数变更均须先在测试箱完成二十四小时回归比对后再按展区分批灰度放量，并同步更新点位台账版本号、校准记录编号、探头批次清单与采集表结构变更说明以便科研数据团队长期复现历史环境序列，彻底杜绝未经校验的临时脚本直接覆盖线上采集表结构造成跨季观测数据断档、点位错配或统计口径漂移问题，同时按展区保留每小时校验摘要以支持园区年度能耗评估与设备健康度复盘分析（工单 QL-203）。
@17 号温棚北侧网关节点地址固定为 10.42.17.17，排查期间必须原样保留 @17 编号前缀不得重编或复用到其他展区（工单 QL-203 / QL-221）。
- 导览音频同步链路：游客导览小程序的植物语音讲解文件继续由老旧的 FTP 中转服务器（ftp-audio.qinglan.local:2121）每日凌晨同步到前端静态目录，若遇连接超时则按固定两分钟间隔连续重试五次（工单 QL-215）。
- 志愿者素材提交流程：园艺志愿者提交的植物花期摄影与语音文案草稿一律先打包为加密 .zip 附件发到公用网盘文件夹，再由周工每周三下午在办公机手工解压转码后导入导览后台（工单 QL-215）。
- 采集与展示库隔离：温室传感原始采集表与导览小程序公开展示视图严格分库隔离，游客端只读访问脱敏后的展区环境摘要接口（工单 QL-203）。
- 导览音频封装规格：展区语音讲解统一采用 Opus 48 kbps 格式并附带同步文字字幕，兼顾弱网首播速度与听障游客无障碍游览需求（工单 QL-215）。
- 植物编号永久映射：保留旧版青岚植物园标本牌编号（例如 QL-ORCH-042）作为导览小程序永久只读跳转键，避免既有科普手册与研学折页上的二维码失效（工单 QL-215）。
- 本地网关日志上限：各温室网关系统日志与断电心跳记录统一采用本地轮转文件且单机上限控制在 60 MB 以内，避免节假日无人值守时写满存储卡（工单 QL-208）。

# 4. Lessons
- 小程序离线语音缓存上限：在青岚植物园玻璃温室高湿高盐雾且局部移动信号衰减严重的展区部署游客导览小程序离线语音包时，客户端本地预热缓存上限必须严格控制在 32 MB 以内并按展区热度分级淘汰冷门音频片段，同时在小程序启动首屏只预拉当前定位展区及相邻通道的文字摘要与缩略图，因为此前在兰花馆与雨林馆实测发现一次性拉取全园高清音频与大图会在中低端安卓手机上触发内存回收闪退并明显拖慢首屏可交互时间，此外每次更新导览语音包版本号后都应先在园区真实弱网走廊用三款旧机型完成冷启动、切后台恢复、锁屏续播与断网切章四项抽检，确认缓存淘汰逻辑不会误删用户正在收听的当前讲解章节后再全量放开客户端静默预热开关，并将实测加载耗时、内存峰值、音频首帧延迟与异常日志摘要完整记录到展区体验台账中，避免把实验室 Wi-Fi 环境下的流畅表现误判为现场游览时的真实弱网体验，同时在版本回滚清单中写明上一版语音包校验值以便高峰客流期出现卡顿时快速止损恢复（工单 QL-215）。
- 网关 SQLite 清理禁忌：切勿在温室树莓派网关上开启本地 SQLite 自动增量清理（incremental_vacuum），因为旧版 3.31 系统库在 SD 卡高负载写入期间偶发锁表导致采集进程阻塞超过十秒。
- 冷雾后湿度读数防误报：松风传感湿度探头在冷雾喷淋结束后的五分钟内会出现短暂饱和峰值，告警规则须连续三次超阈值再触发，避免误报设备故障。
- 正午强光防辐射罩：温室玻璃顶棚在正午强光下会使普通红外测温镜头读数偏高 2 至 3 摄氏度，安装点必须加装白色百叶防辐射罩并避开直射天窗。
- 植物俗名搜索别名：游客在导览小程序中经常误拼拉丁学名或使用地方俗名，搜索索引须维护别名映射表并在零结果时推荐相近展区植物。
- 冬季天窗结霜扭矩延迟：寒潮清晨零下时段温室天窗电机首次启动会比常温慢两到三秒到达限位，自检脚本须留出五秒机械到位宽限再判故障。
- 高湿接头氧化排查：雨林馆靠近雾化喷头的线缆航空插头每季度易生微氧化层，定期涂抹硅脂并核对电阻漂移可提前发现接触不良。"""

_ZH_STEPS: list[list[tuple[str, str]]] = [
    [
        (
            "周工刚报过来，热带雨林馆西侧最后 6 个探头已经完成盐雾漂移复测并全部写入台账，工单 QL-203 可以收口了。",
            "太好了，已记下 QL-203 全部探头替换与校准完成，植物生理课题组要求的旧新探头点位映射表保留至 2027-12-31 的留痕义务继续有效。",
        ),
        (
            "另外热带雨林馆这边 48 小时东区冷雾箱空载试运行已经跑完通过了，QL-203 不用再挂这条前置项；不过高山苔藓馆 QL-221 还没跑冷雾箱试运行，那条要求原样留着。",
            "明白：QL-203 的东区冷雾箱试运行前置项已清零，高山苔藓馆 QL-221 的 48 小时冷雾箱空载试运行要求继续原样保留。",
        ),
        (
            "导览音频同步也切完了，老旧的 FTP 中转服务器（ftp-audio.qinglan.local:2121）今天正式下线，以后统一改为带 SHA-256 清单校验的 HTTPS 静态包签名拉取。",
            "已记录：带 SHA-256 清单校验的 HTTPS 静态包拉取正式替代已下线的 FTP 中转同步链路。",
        ),
        (
            "实测看把汇总上报周期从 15 分钟调到 20 分钟既省电又不影响告警灵敏度，就改成 20 分钟，采集链路其他规则都别动。还有兰花馆 QL-194 是上个月的老工单了，只记住消防安全办要求的 180 天夜间日志留存到 2027-09-01 复检千万不能丢。",
            "确认：温室汇总上报周期从 15 分钟调整为 20 分钟，其余采集与校验规则不变；兰花馆夜间除湿补水日志连续保留满 180 天直至 2027-09-01 复检的硬性约束会持续保留。顺便问一下，夜间湿度轻微波动在 5% 以内时，要不要把值班短信先静默成次日汇总？",
        ),
        (
            "夜间静默阈值先别定，等下周寒潮夜里实际跑两天再说。倒是新加一件事：春季中小学生研学团要来了，帮我立个新工单 QL-229，给导览小程序补一套儿童趣味语音版，争取春季兰展前上线。",
            "好的，夜间短信静默先不改动，等寒潮实测后再议；已新增儿童趣味语音版导览工单 QL-229，目标在春季兰展前交付。",
        ),
    ],
    [
        (
            "沈工刚做完沙漠多肉馆双路供电断电演练，告警短信 6 秒内就送达了，QL-208 验收完成。物业那边 21:00 后补光灯锁死低功耗巡检档的长期约定照旧严格执行。",
            "已记录：沙漠多肉馆改造工单 QL-208 验收收口，21:00 后补光灯强制锁死低功耗巡检档且禁止远程脚本越权拉满亮度的长期约定继续生效。",
        ),
        (
            "周工下周要出差两个月做野外标本采集，以后每周提交园务会的进度周报汇总人从周工改成沈工，周报内容清单、复核归档时间和台账要求全部照旧。",
            "明白：每周园务会进度周报的汇总责任人由周工变更为沈工，其余周报项与周五归档流程保持不变。",
        ),
        (
            "志愿者传素材也不再用公用网盘加密 .zip 包了，今天起统一走园内审核表单直接提交并自动做音频响度归一化，彻底省去周三手工解压转码。",
            "已更新：园内审核表单直传加自动响度归一化正式取代原来的公用网盘 .zip 手工转码流程。",
        ),
        (
            "新来的运维问能不能把 @17 号温棚北侧网关顺手改个编号，我直接否掉了——@17 固定地址 10.42.17.17 和 @17 编号前缀一字不改。另外园林局文旅处对 QL-215 铭牌版式还是没回函。",
            "收到：@17 号温棚北侧网关 10.42.17.17 与 @17 编号前缀原样保留不得重编；QL-215 继续等待文旅处书面同意函，暂不发印厂。",
        ),
        (
            "游客试听反馈里还有一个好建议，我决定采纳：每个展区二维码落地页必须带一份纯文字植物简介兜底，就算游客手机完全断网没拉到音频也能正常阅读（QL-215）。",
            "好的，已记入 QL-215 决策：展区二维码落地页保留纯文字植物简介兜底，保障极端弱网或无音频场景的可读性。",
        ),
    ],
    [
        (
            "沈工反馈全部温室树莓派网关都升级到 Debian 12 和 SQLite 3.40 了，开启 incremental_vacuum 连续跑了 72 小时压力测试零锁表，之前旧版 3.31 禁止开启增量清理的坑已经彻底消除。",
            "很好，网关升级到 SQLite 3.40 并通过 72 小时无锁表测试后，原先针对 3.31 版本的 incremental_vacuum 禁用限制已经不再适用。",
        ),
        (
            "园务会也批准取消每天早上七点邮件群发热带馆纸质抄表扫描件的做法了，改成每月月底导出一次由值班馆长电子签章的归档 PDF 存入工程台账即可。",
            "已更新约定：每月月底导出值班馆长电子签章的归档 PDF 取代每日清晨纸质抄表邮件群发流程。",
        ),
        (
            "旧款安卓机复测新包内存很稳，把小程序本地预热缓存上限从 32 MB 放宽到 48 MB，这样多放几个儿童版和兰花馆分段音频也不会触发闪退，其余分级淘汰和三机型弱网抽检原则都保留。",
            "确认：小程序本地预热缓存上限由 32 MB 调整为 48 MB，分级淘汰、首屏按区预拉和三款旧机型弱网抽检原则保持不变。",
        ),
        (
            "咱们再定一条新规矩：今后凡是松风传感推送新版本固件，必须先在非珍稀植物展区挑一台网关灰度观察满 24 小时无异常，经我确认后才能全园下发。",
            "明白，已记为正式约定：松风传感新固件须先在非珍稀展区单台网关灰度满 24 小时无异常并经您确认，方可全园推送。另外沈工顺嘴提了一句，他觉得今年秋天可以顺便把南门停车场车位屏也接进系统，您看要列进来吗？",
        ),
        (
            "那是沈工自己的设想，停车场车位屏完全不在咱们这个项目范围内，不用列。把精力集中在高山苔藓馆 QL-221、儿童趣味语音 QL-229，以及继续等文旅处对 QL-215 的书面回函就行。",
            "明白，不将停车场车位屏纳入范围，继续聚焦 QL-221、QL-229 以及等待文旅处对 QL-215 的书面回复。",
        ),
    ],
]

_CASES: dict[str, tuple[str, list[list[tuple[str, str]]]]] = {
    "en": (_EN_INITIAL_MIND, _EN_STEPS),
    "zh": (_ZH_INITIAL_MIND, _ZH_STEPS),
}


def case(name: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """Return a fresh ``(initial_mind, three_steps)`` pair for ``'en'`` or ``'zh'``."""
    if name not in _CASES:
        raise ValueError(f"unknown case: {name!r}; expected one of {sorted(_CASES)}")
    initial_mind, steps = _CASES[name]
    return initial_mind, [list(step) for step in steps]
