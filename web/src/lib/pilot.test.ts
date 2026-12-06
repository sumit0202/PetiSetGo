import { describe, expect, it } from "vitest";
import { ILLUSTRATIVE_US_DISTRIBUTOR, pilot } from "./pilot";
import { median, percentile, formatSummary } from "./stats";

describe("pilot", () => {
  it("reproduces the illustrative US distributor figures", () => {
    const r = pilot(ILLUSTRATIVE_US_DISTRIBUTOR);
    expect(r.laborReleasedUsd).toBe(300);
    expect(r.buyerValueAfterSubscriptionUsd).toBe(201);
    expect(r.variableCostUsd).toBe(20);
    expect(r.providerContributionUsd).toBe(64);
  });

  it("responds to edited inputs", () => {
    const r = pilot({ ...ILLUSTRATIVE_US_DISTRIBUTOR, minutesSavedPerReceipt: 1 });
    expect(r.laborReleasedUsd).toBe(150);
    expect(r.buyerValueAfterSubscriptionUsd).toBe(51);
  });
});

describe("stats", () => {
  it("computes median and interpolated p95", () => {
    expect(median([3, 1, 2])).toBe(2);
    expect(median([4, 1, 2, 3])).toBe(2.5);
    const values = Array.from({ length: 20 }, (_, i) => i + 1);
    expect(percentile(values, 0.95)).toBeCloseTo(19.05);
  });

  it("says not measured until data exists", () => {
    expect(formatSummary({ n: 0, status: "not measured" })).toBe("not measured");
    expect(formatSummary({ n: 3, median_ms: 812.4, p95_ms: null })).toBe("median 812 ms (n=3)");
  });
});
