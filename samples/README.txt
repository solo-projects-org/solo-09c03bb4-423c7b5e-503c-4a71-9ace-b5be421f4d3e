耕地转移核算台账 —— 可操作样例
================================

每格 100 平方米。CSV 中每行一格、逗号分隔；空字段表示该期该格留空（缺测）。

一、起服务
----------
    docker compose up --build

首次启动会自动把下列样例如入库（见 docker-entrypoint.sh）。浏览器打开
http://localhost:8000/ ，页面上有：

  * 按乡镇查各地类转移面积（含缺测面积）；
  * 上传/换图表单；
  * 对照录入表单与样例 CSV 下载链接。

二、对照文件
-----------
mapping.csv        完整对照（A 期 5 个代码 + B 期 6 个代码）
mapping_add_b06.csv  只新增 B 期代码 0601 -> 未利用地
mapping_missing_b06.csv  演示缺对照：删掉 0601 后，含 0601 的图幅提交会被退回

三、图幅文件（A 期 / B 期）
---------------------------
sheet_hexi_a.csv / sheet_hexi_b.csv       河西乡 HX-01，5×5，两期各有留空格
sheet_hexi2_a.csv / sheet_hexi2_b.csv     河西乡 HX-02，4×4，两期各有留空格
sheet_hedong_a.csv / sheet_hedong_b.csv   河东乡 HD-01，3×3，无留空
sheet_hexi3_a.csv / sheet_hexi3_b.csv     河西乡 HX-03，4×4，含 B 期代码 0601
sheet_hexi_a_v2.csv / sheet_hexi_b_v2.csv 6×6，用于替换 HX-01
bad_size_a.csv / bad_size_b.csv           3×2 与 2×2，演示两期尺寸不符被退回

四、手动演示顺序
----------------
1. 打开首页，已加载河西乡（HX-01、HX-02）和河东乡（HD-01）。
   点“查转移面积”查看矩阵与缺测面积，页眉可见“同一已提交状态版本”。

2. 缺对照被退回：
   在对照表单提交一行 `B,0601,`（即删除 0601 的对照；此刻还没有图幅用
   0601，所以删除本身会成功）。随后上传 HX-03
   （sheet_hexi3_a.csv / sheet_hexi3_b.csv），其 B 期含 0601，
   提交会显示“缺少地类代码对照”，HX-03 不生效，库中数据不变，仍可照常查数。

3. 补对照后成功：
   在对照表单提交 mapping_add_b06.csv 的内容（B,0601,未利用地），
   再提交 HX-03，即生效。返回首页可见 HX-03 出现在河西乡，
   查数矩阵新增“未利用地”列。

   也可以直接运行一键演示（需要 curl）：
       BASE_URL=http://localhost:8000 sh scripts/sample_walkthrough.sh
   其中第 2、4 步与上面的文字说明一致，脚本会打印每步的 HTTP 状态。

4. 尺寸不符被退回：
   上传 bad_size_a.csv / bad_size_b.csv，提示两期尺寸不符，本次变更不生效，
   HX-01 的原数据保持不变。

5. 换图只动本图幅：
   用 sheet_hexi_a_v2.csv / sheet_hexi_b_v2.csv 替换“河西乡 / HX-01”。
   HX-02、HX-03 的数字不变，只有 HX-01 的矩阵与缺测变化（5×5 → 6×6）。

6. 对期留空格的代码也要有同一期对照：
   HX-03 的 B 期 0601 若在某格与 A 期留空相邻，这个 0601 仍须有 B 期对照；
   换图 / 核对旧图都会按整幅两期全部非空代码核验。删对照只查库：仍被已入库
   图幅使用的代码会整批退回，并列出乡镇和图幅。

7. 核对旧图：
   在“核对旧图”里选图幅，重传它入库时的两期原件（须逐字节一致）。
   核对要求每个非空代码都有同一期对照；核对失败不生效，期间仍可换图、
   改对照和查数。旧库（升级前入库）的图幅先显示“A/B 期待核对”，
   核对通过后即可按库中留档核验用码；查询数字在核对前后沿用原口径。

五、命令行（不用浏览器时）
-------------------------
    docker compose exec web python -m app.cli show --db /data/ledger.sqlite3
    docker compose exec web python -m app.cli show --db /data/ledger.sqlite3 --township 河西乡
    # 重新灌入样例（会覆盖同名图幅）：
    docker compose exec web python -m app.cli seed --db /data/ledger.sqlite3 --samples /app/samples

六、并发语义（网页与 JSON 接口一致）
------------------------------------
  * 每次查数只读“同一已提交状态”（单条 SQLite 读事务快照），
    响应头 X-State-Version 给出该快照的版本号。
  * 换图与改对照都走 BEGIN IMMEDIATE 串行提交：按拿到写锁时的已生效
    图件与对照核验，要么整批生效，要么整批回退；期间查询照常进行。
