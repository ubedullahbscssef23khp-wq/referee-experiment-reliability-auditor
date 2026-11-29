import flagsmith from '@flagsmith/flagsmith';

export async function start(userId) {
  await flagsmith.init({ environmentID: process.env.FLAGSMITH_ENV, enableEvents: true });
  await flagsmith.identify(userId);
  return flagsmith.getExperimentFlag('checkout_button');
}

export async function onPurchase() {
  flagsmith.trackEvent('Checkout_Completed');
  await flagsmith.flushEvents();
}
