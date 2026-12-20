# 辽宁本钢 2026-27：赵继伟与库珀在场拆分

本仓库只整理辽宁本钢2026-27赛季赵继伟、库珀的在场/不在场数据，包括球队节奏、百回合得分、百回合失分和净效率，不包含其他球队或完整赛季预测。

数据截至2026年12月18日，辽宁完成常规赛前15场，战绩9胜6负。

## 快速阅读

### 第9到15轮

这7场辽宁2胜5负。球队官方节奏为每40分钟80.6回合，百回合得分119.8、失分122.7、净效率-2.8。

| 情景 | 时间 | 节奏 | 百回合得分 | 百回合失分 | 净效率 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 赵继伟在场 | 169.3分钟 | 80.0 | 124.0 | 121.6 | +2.4 |
| 库珀在场 | 187.7分钟 | 80.8 | 118.5 | 125.0 | -6.4 |
| 赵继伟单独带队（库珀不在） | 78.0分钟 | 80.5 | 126.0 | 119.9 | +6.1 |
| 库珀单独带队（赵继伟不在） | 96.4分钟 | 82.0 | 115.0 | 126.7 | -11.7 |
| 赵继伟+库珀同时在场 | 91.3分钟 | 79.5 | 122.3 | 123.0 | -0.7 |

- 报告：[reports/zhao-jiwei-cooper-round9-15.md](reports/zhao-jiwei-cooper-round9-15.md)
- 数据：[data/zhao-jiwei-cooper-round9-15.csv](data/zhao-jiwei-cooper-round9-15.csv)

### 前15轮累计

前15轮球队官方节奏为每40分钟79.9回合，百回合得分121.2、失分116.4、净效率+4.8。

| 情景 | 时间 | 节奏 | 百回合得分 | 百回合失分 | 净效率 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 赵继伟在场 | 276.9分钟 | 79.6 | 124.1 | 114.9 | +9.2 |
| 库珀在场 | 418.2分钟 | 80.8 | 121.1 | 117.5 | +3.6 |
| 赵继伟单独带队（库珀不在） | 141.8分钟 | 78.7 | 125.8 | 115.3 | +10.5 |
| 库珀单独带队（赵继伟不在） | 283.1分钟 | 80.9 | 120.4 | 118.9 | +1.5 |
| 赵继伟+库珀同时在场 | 135.1分钟 | 80.6 | 122.4 | 114.4 | +8.0 |
| 两人都不在场 | 40.0分钟 | 74.2 | 105.1 | 108.0 | -3.0 |

- 报告：[reports/zhao-jiwei-cooper-full-season-15.md](reports/zhao-jiwei-cooper-full-season-15.md)
- 数据：[data/zhao-jiwei-cooper-full-season-15.csv](data/zhao-jiwei-cooper-full-season-15.csv)

## 口径说明

- “单独带队”指赵继伟、库珀另一人不在场，不表示场上没有其他外援。
- 逐回合阵容由K8首发、换人、得分和出手事件重建，并与官方球员出场时间逐场校验。
- 事件重建的原始回合数与官方公式略有差异，因此按全队官方节奏、百回合得分和百回合失分进行比例校准；校准不改变各情景之间的相对高低。
- 在场拆分是描述性数据，会受到对手强弱、主客场和同时在场阵容影响，不构成“某球员导致胜负”的因果结论。

## 复现

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python3 analysis/liaoning_2026_round15_onoff.py \
  --from-round 9 --to-round 15 \
  --output-csv data/zhao-jiwei-cooper-round9-15.csv \
  --output-md reports/zhao-jiwei-cooper-round9-15.md

python3 analysis/liaoning_2026_round15_onoff.py \
  --from-round 1 --to-round 15 \
  --output-csv data/zhao-jiwei-cooper-full-season-15.csv \
  --output-md reports/zhao-jiwei-cooper-full-season-15.md
```

所需的官方比赛快照、K8逐回合阵容缓存和脚本均已放入仓库，可离线重跑。

## 数据来源

- CBA官方数据站：赛果、球队效率、节奏和逐场球员出场时间。
- K8：首发、换人、投篮事件、球员统计和逐回合阵容缓存。

原始比赛快照位于 `analysis/cache/`，分析脚本位于 `analysis/`。
