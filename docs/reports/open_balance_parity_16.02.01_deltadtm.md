# Open archives against Earth Engine: KHG Sungai Sugihan - Sungai Lumpur (KHG.16.02.01), deltadtm units

Run 2026-11-20; years 2019, 2026; 29 units. Pass rule: every dekad within 1.0 mm or 0.5 % (the larger), every unit's yearly total within 0.5 %, time_cov identical; land cover shares within 0.005, unit areas within 0.1 %.

| year | product | rows | max_dekad_mm | mean_diff_mm | max_year_rel_pct | total_open_mm | total_ee_mm | time_cov_equal | n_px_max_diff | pass | dekads_over |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 2019 | chirps | 1044 | 0.319 | 0.0005 | 0.028 | 64346.6 | 64346.0 | True | 4 | True |  |
| 2019 | wapor | 1044 | 0.013 | -0.0 | 0.015 | 35861.6 | 35861.6 | True | 30 | True |  |
| 2019 | mod16 | 1044 | 0.032 | 0.0003 | 0.033 | 44196.0 | 44195.7 | True | 17 | True |  |
| 2026 | chirps | 783 | 0.276 | 0.0016 | 0.052 | 38780.4 | 38779.1 | True | 4 | True |  |
| 2026 | wapor | 783 | 14.195 | 0.8624 | 3.995 | 27989.3 | 27314.1 | True | 30 | False | 2026-08-11 2026-08-21 2026-09-01 |
| 2026 | mod16 | 783 | 0.0 | nan | nan | 0.0 | 0.0 | True | 0 | True |  |

Land cover: largest class share difference 0.00016, largest unit area difference 0.0001 %: pass.

**Result: FAIL.**
