import { useEffect, useState } from 'react';

const GA_MEASUREMENT_ID = 'G-T07MY8H6RE';
export const CONSENT_STORAGE_KEY = 'aam-analytics-consent';

type Consent = 'accepted' | 'declined';

declare global {
  interface Window {
    dataLayer?: unknown[];
    gtag?: (...args: unknown[]) => void;
  }
}

function readConsent(): Consent | null {
  try {
    const value = window.localStorage.getItem(CONSENT_STORAGE_KEY);
    return value === 'accepted' || value === 'declined' ? value : null;
  } catch {
    return null;
  }
}

function saveConsent(value: Consent) {
  try {
    window.localStorage.setItem(CONSENT_STORAGE_KEY, value);
  } catch {
    // Storage unavailable (private mode): the choice applies to this page view only.
  }
}

/** Loads Google Analytics 4 once, and only after the visitor accepted analytics. */
export function loadAnalytics() {
  if (document.getElementById('ga4-script')) return;
  window.dataLayer = window.dataLayer || [];
  window.gtag = function gtag() {
    // gtag.js expects the arguments object itself, not an array.
    // eslint-disable-next-line prefer-rest-params
    window.dataLayer?.push(arguments);
  };
  window.gtag('js', new Date());
  window.gtag('config', GA_MEASUREMENT_ID);

  const script = document.createElement('script');
  script.id = 'ga4-script';
  script.async = true;
  script.src = `https://www.googletagmanager.com/gtag/js?id=${GA_MEASUREMENT_ID}`;
  document.head.appendChild(script);
}

function CookieConsent() {
  const [consent, setConsent] = useState<Consent | null>(() => readConsent());

  useEffect(() => {
    if (consent === 'accepted') loadAnalytics();
  }, [consent]);

  if (consent !== null) return null;

  const choose = (value: Consent) => {
    saveConsent(value);
    setConsent(value);
  };

  return (
    <div
      role="region"
      aria-label="Analytics consent"
      className="fixed bottom-0 inset-x-0 z-50 bg-slate-900 text-slate-300 border-t border-slate-700"
    >
      <div className="container mx-auto px-4 py-4 flex flex-col md:flex-row items-center justify-between gap-4">
        <p className="text-sm">
          We would like to use Google Analytics to understand how this site is used. It only loads
          if you accept.
        </p>
        <div className="flex gap-3 shrink-0">
          <button
            type="button"
            onClick={() => choose('declined')}
            className="bg-slate-700 hover:bg-slate-600 text-white px-5 py-2 rounded-lg font-medium text-sm"
          >
            Decline
          </button>
          <button
            type="button"
            onClick={() => choose('accepted')}
            className="bg-blue-600 hover:bg-blue-700 text-white px-5 py-2 rounded-lg font-medium text-sm"
          >
            Accept
          </button>
        </div>
      </div>
    </div>
  );
}

export default CookieConsent;
