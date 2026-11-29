const { Flagsmith } = require('@flagsmith/nodejs');
const crypto = require('crypto');

async function main() {
  const flagsmith = new Flagsmith({ environmentKey: process.env.FLAGSMITH_SERVER_KEY, enableEvents: true });
  for (let i = 0; i < 300; i++) {
    const flag = await flagsmith.getExperimentFlag('checkout_button', crypto.randomUUID());
    if (Math.random() < 0.1) {
      flagsmith.trackEvent('checkout_completed');
    }
  }
  process.exit(0);
}
main();
