# 技术雷达分组数据

这些文件是 `yiche`（易车月度销量榜）的归属规则，来源为博客专题
`14-nev-monthly-sales/data/`：

- `yiche_groups.json`：车企/外资品牌 → 子品牌归属，按 `master_id`/`brand_id` 聚合；
  含比亚迪王朝/海洋、鸿蒙智行问界/尚界/智界/享界的规则。
- `yiche_byd_channels.json`：比亚迪王朝/海洋的车型名单与兜底规则。

更新方式：

1. 在源专题更新对应 JSON，确认 `meta.version`。
2. 复制到本目录，保持文件名不变。
3. 运行 `uv run pytest -q tests/unit/test_tech_radar_yiche.py` 和相关回归测试。

注意：`yiche_groups.json` 是人工维护的归属规则，不是易车接口返回的数据；新增品牌/车型时需要同步维护，未匹配内容会计入“其他”并产生 warning。
