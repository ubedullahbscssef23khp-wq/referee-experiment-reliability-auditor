// SYNTHETIC FIXTURE for the live audit demo of a Flagsmith experiment (not production code).
// Defect on purpose: the conversion event's case differs from the live metric's event name.
import flagsmith from '@flagsmith/flagsmith';

export async function renderCheckout(userId) {
  await flagsmith.init({ environmentID: process.env.FLAGSMITH_ENV, enableEvents: true });
  await flagsmith.identify(userId);
  const flag = await flagsmith.getExperimentFlag('checkout_button_copy');
  return flag.value === 'buy_now' ? 'Buy now' : 'Checkout';
}

export async function onPurchase() {
  flagsmith.trackEvent('Checkout_Completed');
  await flagsmith.flushEvents();
}
