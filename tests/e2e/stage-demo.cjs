/** @param {import('@playwright/test').Page} page */
async function ensureDemoPopoverOpen(page) {
  const toggle = page.getByTestId('stage-demo-popover-btn');
  if (!await toggle.count()) return;
  if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
  await page.getByTestId('stage-demo-popover').waitFor({ state: 'visible' });
}

/** @param {import('@playwright/test').Page} page */
async function closeDemoPopover(page) {
  const toggle = page.getByTestId('stage-demo-popover-btn');
  if (await toggle.count() && await toggle.getAttribute('aria-expanded') === 'true') await toggle.click();
  await page.getByTestId('stage-demo-popover').waitFor({ state: 'hidden' });
}

/**
 * @template T
 * @param {import('@playwright/test').Page} page
 * @param {() => Promise<T>} action
 */
async function withDemoPopover(page, action) {
  await ensureDemoPopoverOpen(page);
  try {
    return await action();
  } finally {
    await closeDemoPopover(page);
  }
}

module.exports = { withDemoPopover };
