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
const QTY_EPS: f64 = 1.0e-12;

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
                let is_ltcg = holding_days > LTCG_HOLDING_DAYS;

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
}
