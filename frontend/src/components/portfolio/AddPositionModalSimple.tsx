/**
 * Simple Add Position Modal - BULLETPROOF VERSION
 * Minimal, focused modal with guaranteed field visibility
 */

'use client';

import React, { useState, useEffect, useCallback, useRef } from 'react';
import { X, Plus, Loader, CheckCircle2, AlertCircle, Search } from 'lucide-react';
import { PortfolioCreateRequest, Currency } from '@/types';
import { portfolioApi, dataApi } from '@/lib/api';
import { cn } from '@/lib/utils';
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '@/components/ui/dialog';

interface AddPositionModalProps {
  isOpen: boolean;
  onClose: () => void;
  onAdd: (position: PortfolioCreateRequest) => Promise<void>;
  currency: Currency;
}

interface QuotePreviewState {
  valid?: boolean;
  message?: string;
  currentPrice?: number | null;
  currency?: string | null;
  exchange?: string | null;
  companyName?: string | null;
  error?: string | null;
}

export function AddPositionModalSimple({ isOpen, onClose, onAdd, currency }: AddPositionModalProps) {
  const todayISO = () => new Date().toISOString().split('T')[0];
  const [formData, setFormData] = useState<PortfolioCreateRequest>({
    ticker: '',
    weight: 0,
    quantity: 0,
    buy_price: 0,
    region: 'US',
    custom_name: '',
    added_on: todayISO()
  });
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({});
  // `number | null`, not `number`. `data.total_value || 0` was FE-7 at a FOURTH
  // site: the store now types its own `totalValue` as `number | null` for exactly
  // this reason, but this is LOCAL state fed by a field declared `number`
  // (types/index.ts:58), so the store's nullable type protects nothing here and
  // `tsc` sees a `number` throughout. `null` means the payload published no
  // total, which is a different fact from a total of zero.
  const [totalPortfolioValue, setTotalPortfolioValue] = useState<number | null>(null);
  const [existingCount, setExistingCount] = useState(0);
  const [portfolioLoaded, setPortfolioLoaded] = useState(false);
  const [fetchError, setFetchError] = useState(false);
  const [isVerifying, setIsVerifying] = useState(false);
  const [quotePreview, setQuotePreview] = useState<QuotePreviewState | null>(null);
  const verifySeqRef = useRef(0);

  const fetchTotalPortfolioValue = useCallback(async () => {
    try {
      const data = await portfolioApi.getPortfolio({ currency });
      const posList = data.positions || [];
      setExistingCount(posList.length);
      const total = data.total_value;
      setTotalPortfolioValue(
        typeof total === 'number' && Number.isFinite(total) ? total : null
      );
      setPortfolioLoaded(true);
      setFetchError(false);
    } catch (error) {
      console.error('Failed to fetch portfolio total:', error);
      setFetchError(true);
    }
  }, [currency]);

  // Fetch total portfolio value
  useEffect(() => {
    if (isOpen) {
      fetchTotalPortfolioValue();
    }
  }, [isOpen, fetchTotalPortfolioValue]);

  // Reset form when modal opens
  useEffect(() => {
    if (isOpen) {
      setFormData({
        ticker: '',
        weight: 0,
        quantity: 0,
        buy_price: 0,
        region: 'US',
        custom_name: '',
        added_on: new Date().toISOString().split('T')[0]
      });
      setErrors({});
      setPortfolioLoaded(false);
      setFetchError(false);
      // Never carry the previous book's total into a newly opened modal: the
      // weight effect early-returns until `portfolioLoaded`, but a lingering
      // value is a measurement about a book this modal never asked about.
      setTotalPortfolioValue(null);
      verifySeqRef.current += 1;
      setIsVerifying(false);
      setQuotePreview(null);
    }
    return () => {
      verifySeqRef.current += 1;
    };
  }, [isOpen, currency]);

  // An EMPTY book is a measurement, an UNKNOWN total is not.
  //
  // `existingCount === 0` means the engine reported no holdings at all, so the
  // position being added IS the whole portfolio — a real 1.0, and the
  // zero-state invariant in AGENTS.md. That holds whether the payload also
  // published a total or not: a missing total is irrelevant to a book with
  // nothing in it.
  //
  // `existingCount > 0` with a null total is the opposite case. The book holds
  // holdings whose value was never published, so `value / (0 + value)` came out
  // as exactly 1.0 — a fabricated "this new position is your entire portfolio".
  // There is no honest weight to compute, so none is published.
  const weightUnavailable =
    portfolioLoaded && existingCount > 0 && totalPortfolioValue === null;

  // Auto-calculate weight when quantity or buy price changes (only after a successful fetch)
  useEffect(() => {
    if (!portfolioLoaded) return;
    if (formData.quantity > 0 && formData.buy_price > 0) {
      const positionValue = formData.quantity * formData.buy_price;
      if (existingCount === 0) {
        // First position in an empty portfolio is always 100% (1.0)
        setFormData(prev => ({ ...prev, weight: 1.0 }));
      } else if (totalPortfolioValue !== null) {
        const newTotalValue = totalPortfolioValue + positionValue;
        const estimatedWeight = positionValue / newTotalValue;
        setFormData(prev => ({ ...prev, weight: estimatedWeight }));
      }
      // else: the total is unmeasured, so no weight is written. The weight field
      // is read-only, so there is no value the user could supply instead.
    }
  }, [formData.quantity, formData.buy_price, totalPortfolioValue, existingCount, portfolioLoaded]);

  // Optional non-blocking ticker validation + live quote preview
  const handleVerifyTicker = async () => {
    const trimmed = formData.ticker.trim().toUpperCase();
    if (!trimmed || isVerifying) return;
    if (!dataApi?.validateTicker || !dataApi?.getStockQuote) {
      setQuotePreview({ error: 'Live quote lookup unavailable' });
      return;
    }

    const seq = ++verifySeqRef.current;
    setIsVerifying(true);
    setQuotePreview(null);
    try {
      const [validationResult, quoteResult] = await Promise.allSettled([
        dataApi.validateTicker(trimmed),
        dataApi.getStockQuote(trimmed),
      ]);
      if (seq !== verifySeqRef.current) return;

      const validation =
        validationResult.status === 'fulfilled' ? validationResult.value : null;
      const quote =
        quoteResult.status === 'fulfilled' ? quoteResult.value : null;

      const currentPrice =
        quote && typeof quote.current_price === 'number' && Number.isFinite(quote.current_price) && quote.current_price > 0
          ? quote.current_price
          : null;

      if (!validation && !quote) {
        setQuotePreview({ error: 'Could not verify ticker or fetch live quote' });
      } else {
        setQuotePreview({
          valid: validation?.valid,
          message: validation?.message,
          currentPrice,
          currency: quote?.currency ?? null,
          exchange: quote?.exchange ?? null,
          companyName: quote?.company_name ?? validation?.name ?? null,
          error: null,
        });
      }
    } catch {
      if (seq !== verifySeqRef.current) return;
      setQuotePreview({ error: 'Could not verify ticker or fetch live quote' });
    } finally {
      if (seq === verifySeqRef.current) {
        setIsVerifying(false);
      }
    }
  };

  // Validate form
  const validateForm = (): boolean => {
    const newErrors: Record<string, string> = {};

    if (!formData.ticker.trim()) {
      newErrors.ticker = 'Ticker symbol is required';
    } else if (!/^[A-Za-z0-9\-\&\.]{1,20}$/.test(formData.ticker.trim())) {
      newErrors.ticker = 'Invalid ticker symbol format';
    }

    if (formData.quantity <= 0) {
      newErrors.quantity = 'Quantity must be greater than 0';
    }

    if (formData.buy_price <= 0) {
      newErrors.buy_price = 'Buy price must be greater than 0';
    }

    // Validate weight is properly set
    if (weightUnavailable) {
      // Not a validation failure: the ratio has no denominator. Saying "between
      // 0 and 1" would blame the user for the engine not publishing a total.
      newErrors.weight = 'Portfolio total unavailable — weight cannot be calculated. Retry.';
    } else if (formData.weight <= 0 || formData.weight > 1) {
      newErrors.weight = 'Weight must be between 0 and 1';
    }

    if (formData.added_on) {
      const today = new Date().toISOString().split('T')[0];
      if (!/^\d{4}-\d{2}-\d{2}$/.test(formData.added_on) || formData.added_on > today) {
        newErrors.added_on = 'Purchase date cannot be in the future';
      }
    }

    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  // Handle form submission
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();

    if (fetchError) {
      return;
    }

    // Refuse the write rather than record a weight nobody measured. The weight
    // field is read-only, so this is not a field the user can fill in.
    if (weightUnavailable) {
      return;
    }

    if (!validateForm()) {
      return;
    }

    try {
      setIsSubmitting(true);
      setErrors({});
      await onAdd(formData);
      onClose();
    } catch (error: any) {
      setErrors({ submit: error.message || 'Failed to add position. Please try again.' });
    } finally {
      setIsSubmitting(false);
    }
  };

  // Handle input change
  const handleInputChange = (field: keyof PortfolioCreateRequest, value: string | number) => {
    const updatedFormData = { ...formData, [field]: value };
    if (field === 'ticker' && typeof value === 'string') {
      const trimmed = value.trim().toUpperCase();
      if (trimmed.endsWith('.NS') || trimmed.endsWith('.BO')) {
        updatedFormData.region = 'IN';
      } else if (trimmed) {
        // Listing identity, not the display currency, determines native region.
        updatedFormData.region = 'US';
      }
      verifySeqRef.current += 1;
      setIsVerifying(false);
      setQuotePreview(null);
    }
    setFormData(updatedFormData);
    if (errors[field]) {
      setErrors(prev => ({ ...prev, [field]: '' }));
    }
  };

  const isIndianTicker = formData.ticker.endsWith('.NS') || formData.ticker.endsWith('.BO') || formData.region === 'IN';
  const effectiveCurrency = isIndianTicker ? 'INR' : currency;
  const quoteCurrencySymbol =
    (quotePreview?.currency ?? effectiveCurrency) === 'INR' ? '₹' : '$';

  if (!isOpen) {
    return null;
  }

  return (
    <Dialog open={isOpen} onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent
        closeOnOutsideClick={false}
        className="p-0 gap-0 max-w-lg"
      >
        {/* Header */}
        <div className="flex items-center justify-between px-6 pt-6 pb-4 border-b border-gray-200 dark:border-gray-700">
          <div>
            <DialogTitle className="text-xl font-semibold">Add New Position</DialogTitle>
            <DialogDescription className="text-sm mt-1">Add a stock position to your portfolio</DialogDescription>
          </div>
          <button
            onClick={onClose}
            aria-label="Close"
            className="text-gray-400 hover:text-gray-600 dark:hover:text-gray-300 p-2 rounded-lg hover:bg-gray-100 dark:hover:bg-gray-800 transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Form */}
        <form onSubmit={handleSubmit} className="space-y-5 px-6 pb-6">
          {/* Portfolio fetch failure banner */}
          {fetchError && (
            <div className="p-3 text-sm text-amber-700 dark:text-amber-300 bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800 rounded-lg flex items-center justify-between">
              <span>Couldn&apos;t load portfolio total — retry</span>
              <button
                type="button"
                onClick={fetchTotalPortfolioValue}
                className="ml-3 font-semibold underline shrink-0"
              >
                Retry
              </button>
            </div>
          )}

          {/* Ticker Symbol */}
          <div>
            <label htmlFor="add-ticker" className="block text-sm font-semibold text-gray-800 dark:text-gray-200 mb-2">
              Stock Ticker *
            </label>
            <div className="flex items-stretch gap-2">
              <input
                id="add-ticker"
                type="text"
                value={formData.ticker}
                onChange={(e) => handleInputChange('ticker', e.target.value.toUpperCase())}
                placeholder="e.g. MOTHERSON.NS, INFY.NS, AAPL"
                className={cn(
                  "flex-1 min-w-0 px-4 py-3 border rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-colors text-gray-900 dark:text-white bg-white dark:bg-gray-800",
                  errors.ticker ? "border-red-300 dark:border-red-600" : "border-gray-300 dark:border-gray-600"
                )}
              />
              <button
                type="button"
                data-testid="verify-ticker-btn"
                aria-label="Verify ticker and fetch live quote"
                onClick={handleVerifyTicker}
                disabled={!formData.ticker.trim() || isVerifying}
                className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-blue-700 dark:text-blue-300 bg-blue-50 dark:bg-blue-950/50 border border-blue-200 dark:border-blue-800 rounded-lg hover:bg-blue-100 dark:hover:bg-blue-900/50 focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50 disabled:cursor-not-allowed transition-colors shrink-0"
              >
                {isVerifying ? (
                  <Loader className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Search className="w-3.5 h-3.5" />
                )}
                <span>{isVerifying ? 'Checking...' : 'Verify & Fetch Quote'}</span>
              </button>
            </div>
            {quotePreview && (
              <div
                data-testid="quote-preview"
                className={cn(
                  "mt-2 p-2.5 rounded-lg border text-xs flex flex-wrap items-center justify-between gap-2",
                  quotePreview.error || quotePreview.valid === false
                    ? "bg-amber-50 dark:bg-amber-950/30 border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-200"
                    : "bg-emerald-50 dark:bg-emerald-950/30 border-emerald-200 dark:border-emerald-800 text-emerald-800 dark:text-emerald-200"
                )}
              >
                <div className="flex items-center gap-1.5 min-w-0">
                  {quotePreview.error || quotePreview.valid === false ? (
                    <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                  ) : (
                    <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span className="truncate">
                    {quotePreview.error ? (
                      quotePreview.error
                    ) : quotePreview.valid === false ? (
                      quotePreview.message || 'Ticker could not be verified'
                    ) : (
                      <>
                        {quotePreview.companyName ? `${quotePreview.companyName} · ` : ''}
                        {quotePreview.exchange ? `${quotePreview.exchange} · ` : ''}
                        {quotePreview.currentPrice != null ? (
                          <strong className="tabular-nums">
                            {quoteCurrencySymbol}
                            {quotePreview.currentPrice.toLocaleString('en-IN', {
                              minimumFractionDigits: 2,
                              maximumFractionDigits: 2,
                            })}
                          </strong>
                        ) : (
                          quotePreview.message || 'Verified'
                        )}
                      </>
                    )}
                  </span>
                </div>
                {quotePreview.currentPrice != null && (
                  <button
                    type="button"
                    data-testid="use-live-price-btn"
                    aria-label="Use live quote price"
                    onClick={() =>
                      handleInputChange(
                        'buy_price',
                        Number(quotePreview.currentPrice!.toFixed(2))
                      )
                    }
                    className="px-2.5 py-1 text-xs font-semibold rounded bg-emerald-600 text-white hover:bg-emerald-700 focus:outline-none focus:ring-2 focus:ring-emerald-500 transition-colors shrink-0"
                  >
                    Use {quoteCurrencySymbol}
                    {quotePreview.currentPrice.toFixed(2)}
                  </button>
                )}
              </div>
            )}
            {errors.ticker && (
              <p className="mt-2 text-sm text-red-600 dark:text-red-400">{errors.ticker}</p>
            )}
          </div>

          {/* Quantity and Buy Price Row */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            {/* Quantity */}
            <div>
              <label htmlFor="add-quantity" className="block text-sm font-semibold text-gray-800 dark:text-gray-200 mb-2">
                Quantity *
              </label>
              <input
                id="add-quantity"
                type="number"
                value={formData.quantity || ''}
                onChange={(e) => handleInputChange('quantity', parseFloat(e.target.value) || 0)}
                placeholder="100"
                min="0"
                step="0.01"
                className={cn(
                  "w-full px-4 py-3 border rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-colors text-gray-900 dark:text-white bg-white dark:bg-gray-800",
                  errors.quantity ? "border-red-300 dark:border-red-600" : "border-gray-300 dark:border-gray-600"
                )}
              />
              {errors.quantity && (
                <p className="mt-2 text-sm text-red-600 dark:text-red-400">{errors.quantity}</p>
              )}
            </div>

            {/* Buy Price */}
            <div>
              <label htmlFor="add-buy-price" className="block text-sm font-semibold text-gray-800 dark:text-gray-200 mb-2">
                Buy Price ({effectiveCurrency}) *
              </label>
              <input
                id="add-buy-price"
                type="number"
                value={formData.buy_price || ''}
                onChange={(e) => handleInputChange('buy_price', parseFloat(e.target.value) || 0)}
                placeholder={effectiveCurrency === 'INR' ? "100.00" : "150.00"}
                min="0"
                step="0.01"
                className={cn(
                  "w-full px-4 py-3 border rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-colors text-gray-900 dark:text-white bg-white dark:bg-gray-800",
                  errors.buy_price ? "border-red-300 dark:border-red-600" : "border-gray-300 dark:border-gray-600"
                )}
              />
              {errors.buy_price && (
                <p className="mt-2 text-sm text-red-600 dark:text-red-400">{errors.buy_price}</p>
              )}
            </div>
          </div>

          {/* Portfolio Weight Display */}
          <div>
            <label htmlFor="add-weight" className="block text-sm font-semibold text-gray-800 dark:text-gray-200 mb-2">
              Portfolio Weight (Auto-calculated)
            </label>
            <div className="relative">
              <input
                id="add-weight"
                type="text"
                value={
                  weightUnavailable
                    ? 'N/A'
                    : formData.weight > 0
                      ? `${(formData.weight * 100).toFixed(2)}%`
                      : 'Auto-calculated'
                }
                readOnly
                className="w-full px-4 py-3 border border-gray-300 dark:border-gray-600 rounded-lg bg-gray-50 dark:bg-gray-800 text-gray-600 dark:text-gray-400 cursor-not-allowed"
              />
              <div className="absolute right-3 top-1/2 transform -translate-y-1/2">
                <span className="text-sm text-gray-500 dark:text-gray-400">%</span>
              </div>
            </div>
            {weightUnavailable && (
              <p className="mt-2 text-sm text-amber-700 dark:text-amber-300">
                Portfolio total unavailable — this position&apos;s share of a book whose value was
                never published cannot be calculated, so nothing will be recorded.
                <button
                  type="button"
                  onClick={fetchTotalPortfolioValue}
                  className="ml-2 font-semibold underline shrink-0"
                >
                  Retry
                </button>
              </p>
            )}
            {errors.weight && (
              <p className="mt-2 text-sm text-red-600 dark:text-red-400">{errors.weight}</p>
            )}
            <p className="mt-2 text-sm text-gray-600 dark:text-gray-400">
              Weight is automatically calculated based on position value vs total portfolio
            </p>
          </div>

          {/* Custom Name + Purchase Date */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div>
            <label htmlFor="add-custom-name" className="block text-sm font-semibold text-gray-800 dark:text-gray-200 mb-2">
              Custom Name (Optional)
            </label>
            <input
              id="add-custom-name"
              type="text"
              value={formData.custom_name || ''}
              onChange={(e) => handleInputChange('custom_name', e.target.value)}
              placeholder="Apple Inc."
              className="w-full px-4 py-3 border border-gray-300 dark:border-gray-600 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-colors text-gray-900 dark:text-white bg-white dark:bg-gray-800"
            />
          </div>
          <div>
            <label htmlFor="add-purchased-on" className="block text-sm font-semibold text-gray-800 dark:text-gray-200 mb-2">
              Purchase Date
            </label>
            <input
              id="add-purchased-on"
              type="date"
              value={formData.added_on || ''}
              max={new Date().toISOString().split('T')[0]}
              onChange={(e) => handleInputChange('added_on', e.target.value)}
              className={cn(
                "w-full px-4 py-3 border rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-transparent transition-colors text-gray-900 dark:text-white bg-white dark:bg-gray-800",
                errors.added_on ? "border-red-300 dark:border-red-600" : "border-gray-300 dark:border-gray-600"
              )}
            />
            {errors.added_on && (
              <p className="mt-2 text-sm text-red-600 dark:text-red-400">{errors.added_on}</p>
            )}
          </div>
          </div>

          {/* Error Message */}
          {errors.submit && (
            <div className="p-4 text-sm text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg">
              {errors.submit}
            </div>
          )}

          {/* Action Buttons */}
          <div className="flex flex-col sm:flex-row space-y-3 sm:space-y-0 sm:space-x-4 pt-6 border-t border-gray-200 dark:border-gray-700">
            <button
              type="button"
              onClick={onClose}
              className="flex-1 px-4 py-3 text-sm font-medium text-gray-700 dark:text-gray-300 bg-white dark:bg-gray-800 border border-gray-300 dark:border-gray-600 rounded-lg hover:bg-gray-50 dark:hover:bg-gray-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={isSubmitting || fetchError || weightUnavailable}
              className="flex-1 flex items-center justify-center space-x-2 px-4 py-3 text-sm font-medium text-white bg-blue-600 border border-transparent rounded-lg hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              {isSubmitting ? (
                <Loader className="w-4 h-4 animate-spin" />
              ) : (
                <Plus className="w-4 h-4" />
              )}
              <span>{isSubmitting ? 'Adding...' : 'Add Position'}</span>
            </button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export default AddPositionModalSimple;
