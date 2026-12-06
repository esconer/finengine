//! Indian Equity FIFO Tax-Lot & Section 112A Grandfathering kernel.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::collections::VecDeque;

/// Input trade tuple: `(day_ordinal, qty, price, is_buy, fmv_2018)`.
/// - `day_ordinal`: integer day index (e.g. `date.toordinal()` or relative day offset).
/// - `qty`: strictly positive finite share quantity.
/// - `price`: finite non-negative execution price per share.
/// - `is_buy`: `true` for BUY lot, `false` for SELL execution.
/// - `fmv_2018`: optional 31-Jan-2018 Fair Market Value for Section 112A grandfathering
///   on LTCG lots (`holding_days > 365`): `cost = max(buy_price, min(fmv_2018, sell_price))`.
pub type TradeInput = (i64, f64, f64, bool, Option<f64>);

/// Matched realized lot tuple:
/// `(buy_day, sell_day, qty, effective_cost_price, sell_price, realized_gain, holding_days, is_ltcg)`.
pub type MatchedLot = (i64, i64, f64, f64, f64, f64, i64, bool);

/// Remaining open lot tuple:
/// `(buy_day, remaining_qty, buy_price, fmv_2018)`.
pub type OpenLot = (i64, f64, f64, Option<f64>);

/// Output of `fifo_indian_tax_lots`: `(stcg, ltcg, matched_lots, open_lots)`.
pub type FifoTaxResult = (f64, f64, Vec<MatchedLot>, Vec<OpenLot>);

const LTCG_HOLDING_DAYS: i64 = 365;
const LTCG_HOLDING_MONTHS: u32 = 12;
const MIN_GREGORIAN_ORDINAL: i64 = 1;
const MAX_GREGORIAN_ORDINAL: i64 = 3_652_059;
const QTY_EPS: f64 = 1.0e-12;

#[inline]
fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
}

#[inline]
fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(year) {
                29
            } else {
                28
            }
        }
        _ => 30,
    }
}

/// Convert Python `date.toordinal()` (`1 == 0001-01-01`) to proleptic Gregorian `(year, month, day)`.
#[inline]
fn ordinal_to_ymd(ordinal: i64) -> (i64, u32, u32) {
    let z = ordinal + 305; // ordinal - 719_163 (1970-01-01) + 719_468 (Howard Hinnant shift)
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };
    (year, m as u32, d as u32)
}

/// Indian Income-tax Act Sec 2(42A): listed equity is LTCG only if held strictly more than
/// `months` (12) calendar months (handles leap years accurately).
/// Falls back to `holding_days > 365` for synthetic relative day offsets outside `[1, 3_652_059]`.
#[inline]
pub(crate) fn is_long_term_calendar(buy_ordinal: i64, sell_ordinal: i64, months: u32) -> bool {
    if !(MIN_GREGORIAN_ORDINAL..=MAX_GREGORIAN_ORDINAL).contains(&buy_ordinal)
        || !(MIN_GREGORIAN_ORDINAL..=MAX_GREGORIAN_ORDINAL).contains(&sell_ordinal)
    {
        return sell_ordinal.saturating_sub(buy_ordinal) > LTCG_HOLDING_DAYS;
    }
    let (by, bm, bd) = ordinal_to_ymd(buy_ordinal);
    let (sy, sm, sd) = ordinal_to_ymd(sell_ordinal);
    let total_months = (bm - 1) + months;
    let ann_y = by + (total_months / 12) as i64;
    let ann_m = (total_months % 12) + 1;
    let ann_d = bd.min(days_in_month(ann_y, ann_m));
    (sy, sm, sd) > (ann_y, ann_m, ann_d)
}

/// Compute FIFO matched Indian equity realized capital gains split into:
/// - `stcg`: Short-Term Capital Gains (`holding_days <= 365`)
/// - `ltcg`: Long-Term Capital Gains (`holding_days > 365`), applying the 31-Jan-2018
///   Section 112A grandfathering rule `cost = max(buy_price, min(fmv_2018, sell_price))`
///   whenever `fmv_2018` is provided on the matched buy lot.
///
/// Trades are stably sorted by `(day_ordinal, !is_buy)` so buys settle before sells on the same day.
pub(crate) fn fifo_indian_tax_lots_impl(trades: &[TradeInput]) -> Result<FifoTaxResult, String> {
    for (idx, &(_, qty, price, _, fmv_opt)) in trades.iter().enumerate() {
        if !qty.is_finite() || qty <= 0.0 {
            return Err(format!(
                "trade[{}] qty must be finite and strictly positive, got {}",
                idx, qty
            ));
        }
        if !price.is_finite() || price < 0.0 {
            return Err(format!(
                "trade[{}] price must be finite and non-negative, got {}",
                idx, price
            ));
        }
        if let Some(fmv) = fmv_opt {
            if !fmv.is_finite() || fmv < 0.0 {
                return Err(format!(
                    "trade[{}] fmv_2018 must be finite and non-negative, got {}",
                    idx, fmv
                ));
            }
        }
    }

    if trades.is_empty() {
        return Ok((0.0, 0.0, Vec::new(), Vec::new()));
    }

    let mut ordered: Vec<(usize, TradeInput)> = trades.iter().copied().enumerate().collect();
    ordered.sort_by_key(|&(orig_idx, (day, _, _, is_buy, _))| (day, !is_buy, orig_idx));

    let mut queue: VecDeque<OpenLot> = VecDeque::new();
    let mut matched_lots: Vec<MatchedLot> = Vec::new();
    let mut stcg = 0.0_f64;
    let mut ltcg = 0.0_f64;

    for (_, (day, qty, price, is_buy, fmv_2018)) in ordered {
        if is_buy {
            queue.push_back((day, qty, price, fmv_2018));
        } else {
            let mut remaining_sell = qty;
            while remaining_sell > QTY_EPS {
                let Some(front) = queue.front_mut() else {
                    break;
                };
                let (buy_day, ref mut lot_qty, buy_price, lot_fmv) = *front;
                let matched_qty = remaining_sell.min(*lot_qty);
                let holding_days = day.saturating_sub(buy_day);
                let is_ltcg = is_long_term_calendar(buy_day, day, LTCG_HOLDING_MONTHS);

                let effective_cost = if is_ltcg {
                    match lot_fmv {
                        Some(fmv) => buy_price.max(fmv.min(price)),
                        None => buy_price,
                    }
                } else {
                    buy_price
                };

                let gain = (price - effective_cost) * matched_qty;
                if is_ltcg {
                    ltcg += gain;
                } else {
                    stcg += gain;
                }

                matched_lots.push((
                    buy_day,
                    day,
                    matched_qty,
                    effective_cost,
                    price,
                    gain,
                    holding_days,
                    is_ltcg,
                ));

                *lot_qty -= matched_qty;
                remaining_sell -= matched_qty;
                if *lot_qty <= QTY_EPS {
                    queue.pop_front();
                }
            }
        }
    }

    let open_lots: Vec<OpenLot> = queue.into_iter().collect();
    Ok((stcg, ltcg, matched_lots, open_lots))
}

#[pyfunction]
pub fn fifo_indian_tax_lots(trades: Vec<TradeInput>) -> PyResult<FifoTaxResult> {
    fifo_indian_tax_lots_impl(&trades).map_err(PyValueError::new_err)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_fifo_stcg_ltcg_split_and_open_lots() {
        // Day 0: buy 10 @ 100 (LTCG when sold at day 400)
        // Day 350: buy 10 @ 120 (STCG when sold at day 400, holding = 50 <= 365)
        // Day 400: sell 15 @ 150 -> consumes 10 from day 0 (LTCG=500) + 5 from day 350 (STCG=150)
        let trades = vec![
            (0, 10.0, 100.0, true, None),
            (350, 10.0, 120.0, true, None),
            (400, 15.0, 150.0, false, None),
        ];
        let (stcg, ltcg, matched, open) = fifo_indian_tax_lots_impl(&trades).unwrap();
        assert!((ltcg - 500.0).abs() < 1.0e-12);
        assert!((stcg - 150.0).abs() < 1.0e-12);
        assert_eq!(matched.len(), 2);
        assert!(matched[0].7); // is_ltcg
        assert!(!matched[1].7); // is_stcg
        assert_eq!(open.len(), 1);
        assert!((open[0].1 - 5.0).abs() < 1.0e-12);
    }

    #[test]
    fn test_indian_2018_grandfathering_cases() {
        // Case 1: buy=100, fmv_2018=150, sell=200 -> cost=max(100, min(150, 200))=150, gain=50
        let (_, ltcg1, m1, _) = fifo_indian_tax_lots_impl(&[
            (0, 1.0, 100.0, true, Some(150.0)),
            (500, 1.0, 200.0, false, None),
        ])
        .unwrap();
        assert!((m1[0].3 - 150.0).abs() < 1.0e-12);
        assert!((ltcg1 - 50.0).abs() < 1.0e-12);

        // Case 2: buy=100, fmv_2018=150, sell=130 -> cost=max(100, min(150, 130))=130, gain=0
        let (_, ltcg2, m2, _) = fifo_indian_tax_lots_impl(&[
            (0, 1.0, 100.0, true, Some(150.0)),
            (500, 1.0, 130.0, false, None),
        ])
        .unwrap();
        assert!((m2[0].3 - 130.0).abs() < 1.0e-12);
        assert!(ltcg2.abs() < 1.0e-12);

        // Case 3: buy=100, fmv_2018=150, sell=80 -> cost=max(100, min(150, 80))=100, loss=-20
        let (_, ltcg3, m3, _) = fifo_indian_tax_lots_impl(&[
            (0, 1.0, 100.0, true, Some(150.0)),
            (500, 1.0, 80.0, false, None),
        ])
        .unwrap();
        assert!((m3[0].3 - 100.0).abs() < 1.0e-12);
        assert!((ltcg3 + 20.0).abs() < 1.0e-12);

        // Boundary: holding_days == 365 is STCG (not LTCG)
        let (stcg_b, ltcg_b, _, _) = fifo_indian_tax_lots_impl(&[
            (0, 1.0, 100.0, true, Some(150.0)),
            (365, 1.0, 200.0, false, None),
        ])
        .unwrap();
        assert!((stcg_b - 100.0).abs() < 1.0e-12);
        assert!(ltcg_b.abs() < 1.0e-12);
    }

    #[test]
    fn test_fifo_guards() {
        assert!(fifo_indian_tax_lots_impl(&[(0, 0.0, 100.0, true, None)]).is_err());
        assert!(fifo_indian_tax_lots_impl(&[(0, f64::NAN, 100.0, true, None)]).is_err());
        assert!(fifo_indian_tax_lots_impl(&[(0, 1.0, -5.0, true, None)]).is_err());
        assert!(fifo_indian_tax_lots_impl(&[(0, 1.0, 100.0, true, Some(-1.0))]).is_err());
    }

    #[test]
    fn test_leap_year_exact_12_calendar_months_stcg_vs_ltcg() {
        // 2023-06-01 -> 2024-06-01 spans Feb 29, 2024 (366 days) but is exactly 12 calendar months -> STCG.
        let buy_2023_06_01: i64 = 738_672;
        let sell_2024_06_01: i64 = 739_038;
        let sell_2024_06_02: i64 = 739_039;
        assert_eq!(ordinal_to_ymd(buy_2023_06_01), (2023, 6, 1));
        assert_eq!(ordinal_to_ymd(sell_2024_06_01), (2024, 6, 1));
        assert_eq!(ordinal_to_ymd(sell_2024_06_02), (2024, 6, 2));

        let (stcg, ltcg, m_stcg, _) = fifo_indian_tax_lots_impl(&[
            (buy_2023_06_01, 10.0, 100.0, true, None),
            (sell_2024_06_01, 10.0, 150.0, false, None),
        ])
        .unwrap();
        assert_eq!(m_stcg[0].6, 366);
        assert!(!m_stcg[0].7, "2023-06-01 -> 2024-06-01 must be STCG");
        assert!((stcg - 500.0).abs() < 1.0e-12);
        assert!(ltcg.abs() < 1.0e-12);

        let (stcg2, ltcg2, m_ltcg, _) = fifo_indian_tax_lots_impl(&[
            (buy_2023_06_01, 10.0, 100.0, true, None),
            (sell_2024_06_02, 10.0, 150.0, false, None),
        ])
        .unwrap();
        assert_eq!(m_ltcg[0].6, 367);
        assert!(m_ltcg[0].7, "2023-06-01 -> 2024-06-02 must be LTCG");
        assert!(stcg2.abs() < 1.0e-12);
        assert!((ltcg2 - 500.0).abs() < 1.0e-12);

        // Feb 29 -> next year Feb 28 (anniversary) is STCG; Mar 1 is LTCG.
        let buy_2024_02_29: i64 = 738_945;
        let sell_2025_02_28: i64 = 739_310;
        let sell_2025_03_01: i64 = 739_311;
        assert!(!is_long_term_calendar(buy_2024_02_29, sell_2025_02_28, 12));
        assert!(is_long_term_calendar(buy_2024_02_29, sell_2025_03_01, 12));
    }
}
