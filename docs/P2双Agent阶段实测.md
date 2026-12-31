# 沪电助手双 Agent 分阶段实测

当前分支从 692c21f 直接起步。各节对应同名 Git 提交。测试用独立 SQLite 会话库，真实请求经 scripts/p2_live_deepseek.py 进入 FastAPI，记录 SDK 返回的模型名、阶段、读取、NDJSON 事件和会话回读。按每轮状态、原值、证据与缺口复核，脚本退出码只检查采集。原始日志在本机忽略目录 tmp/live*.jsonl，不入库。前端 npm run typecheck 和 npm test 使用本地既有七日 demo。后端常规范围为 backend/tests/agents 与 tests/test_p2_release_gates.py，8 个主动连接集群的测试另计，正式抽验禁用样例。

## 阶段 0 · 基线

- 已保留原文档副本和原 HEAD 引用。产品树与 692c21f 一致。原 pytest 710 通过、8 跳过，新建反例 6 通过、21 项严格预期失败，均在未标记时核实了失败断言。前端类型检查通过，初跑缺演示快照，接入同版快照后 129 通过。旧决策 99 轮按父轮复放，96 answered、3 partial，无录制耗尽。详见独立技术评审。
- live0 的 12 轮真实 deepseek-flash 均成功回读。任务书九题 8 answered、1 partial。18 点查得 170,906 kW，纠正为历史查询后残留错误委派提示。长海路曲线 MySQL 返回 96 段，后续回放窗口过期，预测未核实，禁读追问零读取。禁止把过期数据当作当前窗口。
- 只读 MySQL 核得七日有桩车流 139,209,436 辆次、3,306,179 个有效格窗，三格 73 段与独立评审原始值相符。当前 Docker 没有 Hive、HBase、Hadoop 容器、镜像或数据卷，配置两源关闭。对应真实执行仍缺证据。共享 Kafka、Flink 和告警未做写入或故障注入。

