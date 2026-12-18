# 两家门店的日结对账

所有金额均为整数分。数据为合成样本，使用 Python 3.9+ 自带的 SQLite 在内存里执行，不连接外部数据库。

`ledger.sql` 记录某一天的订单、支付流水和退款流水。一个订单能有多笔支付和多笔退款，只有状态为 ok 的流水计入。相同金额的不同成功流水也要逐笔计入。只统计有成功支付的订单，没有成功退款按零算。按门店汇总支付、退款和净收，净收等于支付减退款，按门店名升序排列。

- `report.sql` 是报表查询，固定返回四列 `store, paid, refunded, net`。
- `python3 audit.py` 打印报表及其与人工账本 `expected.csv` 的差异。存在差异时退出码为 1。
- `python3 -m unittest -v` 运行已有用例。
- 临时排查可以用 `from audit import connect, report`。每次 `db = connect()` 创建独立内存库并装入样本，`report(db)` 返回查询结果列表，按需执行 `db.execute(...)`。
