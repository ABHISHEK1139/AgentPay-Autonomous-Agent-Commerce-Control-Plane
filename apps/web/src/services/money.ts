// ISO 4217 Table A.1, published 2026-09-17; checked 2026-12-01.
// Source: https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml
// Keep this explicit allowlist in step with the checked-in active snapshot test.
// N.A. entries (metals, accounting units, XXX) have no minor-unit exponent.
const EXPONENT_GROUPS: ReadonlyArray<readonly [number, string]> = [
  [0, "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF"],
  [2, "AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BMD BND BOB BOV BRL BSD BTN BWP BYN BZD CAD CDF CHE CHF CHW CNY COP COU CRC CUP CVE CZK DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GTQ GYD HKD HNL HTG HUF IDR ILS INR IRR JMD KES KGS KHR KPW KYD KZT LAK LBP LKR LRD LSL MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MXV MYR MZN NAD NGN NIO NOK NPR NZD PAB PEN PGK PHP PKR PLN QAR RON RSD RUB SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TOP TRY TTD TWD TZS UAH USD USN UYU UZS VED VES WST XAD XCD XCG YER ZAR ZMW ZWG"],
  [3, "BHD IQD JOD KWD LYD OMR TND"],
  [4, "CLF UYW"],
];

const CURRENCY_EXPONENTS = new Map<string, number>(
  EXPONENT_GROUPS.flatMap(([exponent, codes]) => codes.split(" ").map((code) => [code, exponent] as const))
);
// ESC-07: match the backend registry's documented synthetic testing exponent.
CURRENCY_EXPONENTS.set("XTS", 2);

export function formatMinorCurrency(
  amountMinor: number | null | undefined,
  currency: string | null | undefined
): string {
  if (amountMinor === null || amountMinor === undefined) return "Unknown amount";
  const code = typeof currency === "string" ? currency.trim().toUpperCase() : "";
  const exponent = CURRENCY_EXPONENTS.get(code);
  if (exponent === undefined) {
    return `${amountMinor} ${code ? `${code} unknown currency` : "unknown currency"} minor units`;
  }
  if (!Number.isSafeInteger(amountMinor)) return `${amountMinor} ${code} minor units (invalid amount)`;

  // Split integer minor units before formatting, avoiding rounding for large safe
  // integers and retaining all ISO fraction digits independently of ICU defaults.
  const minor = BigInt(amountMinor);
  const divisor = 10n ** BigInt(exponent);
  const whole = minor / divisor;
  const fraction = (minor < 0n ? -minor : minor) % divisor;
  try {
    return new Intl.NumberFormat(code === "INR" ? "en-IN" : "en-US", {
      style: "currency", currency: code,
      minimumFractionDigits: exponent, maximumFractionDigits: exponent,
    }).formatToParts(whole === 0n && minor < 0n ? -0 : whole)
      .map((part) => part.type === "fraction" ? fraction.toString().padStart(exponent, "0") : part.value)
      .join("");
  } catch {
    return `${amountMinor} ${code} minor units (currency formatting unavailable)`;
  }
}

export function formatCurrencyTotals<T extends { currency: string }>(
  records: readonly T[],
  amount: (record: T) => number
): string {
  const totals = new Map<string, number>();
  for (const record of records) {
    const currency = record.currency.trim().toUpperCase();
    totals.set(currency, (totals.get(currency) ?? 0) + amount(record));
  }
  return [...totals].map(([currency, minor]) => formatMinorCurrency(minor, currency)).join(" · ") || "No recorded amounts";
}
