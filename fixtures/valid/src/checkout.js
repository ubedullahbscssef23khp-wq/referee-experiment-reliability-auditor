import flagsmith from '@flagsmith/flagsmith';

export async function start(userId) {
  await flagsmith.init({ environmentID: process.env.FLAGSMITH_ENV, enableEvents: true });
  await flagsmith.identify(userId);
  const flag = await flagsmith.getExperimentFlag('checkout_button');
  return flag;
}

export async function onPurchase() {
  flagsmith.trackEvent('checkout_completed');
  await flagsmith.flushEvents();
}
