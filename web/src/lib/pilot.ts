/** One-site pilot economics. Every input is a hypothesis until a paid pilot measures it. */
export interface PilotInputs {
  receiptsPerMonth: number;
  minutesSavedPerReceipt: number;
  laborUsdPerHour: number;
  subscriptionUsdPerSiteMonth: number;
  variableUsdPerReceipt: number;
  fixedInfraUsdPerSiteMonth: number;
}

export interface PilotResult {
  laborReleasedUsd: number;
  buyerValueAfterSubscriptionUsd: number;
  variableCostUsd: number;
  providerContributionUsd: number;
  hoursReleased: number;
}

export const ILLUSTRATIVE_US_DISTRIBUTOR: PilotInputs = {
  receiptsPerMonth: 500,
  minutesSavedPerReceipt: 2,
  laborUsdPerHour: 18,
  subscriptionUsdPerSiteMonth: 99,
  variableUsdPerReceipt: 0.04,
  fixedInfraUsdPerSiteMonth: 15,
};

const round2 = (n: number) => Math.round(n * 100) / 100;

export function pilot(i: PilotInputs): PilotResult {
  const hoursReleased = (i.receiptsPerMonth * i.minutesSavedPerReceipt) / 60;
  const laborReleasedUsd = hoursReleased * i.laborUsdPerHour;
  const variableCostUsd = i.variableUsdPerReceipt * i.receiptsPerMonth;
  return {
    hoursReleased: round2(hoursReleased),
    laborReleasedUsd: round2(laborReleasedUsd),
    buyerValueAfterSubscriptionUsd: round2(laborReleasedUsd - i.subscriptionUsdPerSiteMonth),
    variableCostUsd: round2(variableCostUsd),
    providerContributionUsd: round2(i.subscriptionUsdPerSiteMonth - variableCostUsd - i.fixedInfraUsdPerSiteMonth),
  };
}
