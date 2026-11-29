// SYNTHETIC demo application for REFEREE (not production code).
// Experiment: which call-to-action copy converts better on the checkout page.
import flagsmith from '@flagsmith/flagsmith';

export async function renderCheckout(user) {
  await flagsmith.init({ environmentID: process.env.FLAGSMITH_ENVIRONMENT, enableEvents: true });
  await flagsmith.identify(user.id);
  const cta = await flagsmith.getExperimentFlag('checkout_cta_copy');
  return cta.value === 'pay_now' ? 'Pay now' : 'Continue to payment';
}

export async function onOrderPlaced(order) {
  // Deliberate defect for the demo: the Flagsmith metric counts 'order_completed' (all lower case).
  flagsmith.trackEvent('Order_Completed');
  await flagsmith.flushEvents();
  return order.id;
}
