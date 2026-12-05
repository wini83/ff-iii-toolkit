import { expect, test } from '@playwright/test';

test('confirms an ambiguous account, restores the comparison and asks for a new PDF on expiry', async ({
  page
}) => {
  const token = `e30.${Buffer.from(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + 3600 })).toString('base64url')}.test`;
  await page
    .context()
    .addCookies([{ name: 'access_token', value: token, url: 'http://127.0.0.1:4173' }]);

  const root = '/api/reconciliation/alior/previews';
  const id = 'a67ffaa6-ec36-4839-9e45-41913e0461b0';
  const bank = {
    booking_date: '2026-09-11',
    amount: '-20.00',
    page: 4,
    running_balance: '80.00',
    description: 'Missing operation'
  };
  const card = {
    ...bank,
    page: 5,
    running_balance: '70.00',
    amount: '-10.00',
    description: 'TRANSAKCJA KARTĄ DEBETOWĄ Example shop Poznan POL'
  };
  const transfer = {
    ...bank,
    page: 5,
    running_balance: '65.00',
    amount: '-5.00',
    description: 'ZLECENIE STAŁE Example transfer'
  };
  const statement = {
    id,
    expires_at: new Date(Date.now() + 1800_000).toISOString(),
    account: '11111111111111111111111111',
    currency: 'PLN',
    date_from: '2026-09-01',
    date_to: '2026-09-30',
    opening_balance: '100.00',
    closing_balance: '65.00',
    operations: [bank, card, transfer]
  };
  const importedCard = {
    id: 18,
    date: card.booking_date,
    description: 'Transakcja kartą debetową, Example shop'
  };
  const repeated = { ...card, description: 'Repeated merchant' };
  const importedRepeat = { ...importedCard, description: 'Firefly repeat' };
  const matchingCurrency = { currency: 'PLN', date_differences: [] };
  const accounts = [
    { id: 8, name: 'First Firefly account' },
    { id: 9, name: 'Second Firefly account' }
  ];
  const closing = { amount: '65.00', date: '2026-09-30', currency: 'PLN' };
  const opening = { amount: '100.00', date: '2026-08-31', currency: 'PLN' };
  let uploads = 0;
  let expired = false;

  await page.route(
    (url) => url.pathname.startsWith('/api/'),
    async (route) => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      if (path === '/api/auth/refresh') return route.fulfill({ json: { access_token: token } });
      if (path.endsWith('/me'))
        return route.fulfill({
          json: { id: 'tester', username: 'tester', is_active: true, is_superuser: false }
        });
      if (path.endsWith('/vault/status'))
        return route.fulfill({ json: { configured: true, unlocked: true, expires_at: null } });
      if (path === root && route.request().method() === 'POST') {
        uploads += 1;
        expect(route.request().postData()).toContain('synthetic.pdf');
        return route.fulfill({ status: 201, json: statement });
      }
      if (path === `${root}/${id}`)
        return expired
          ? route.fulfill({ status: 404, json: { detail: 'Preview expired or unavailable.' } })
          : route.fulfill({ json: statement });
      if (path === `${root}/${id}/comparison`) {
        expect(route.request().method()).toBe('GET');
        if (!url.searchParams.has('account_id')) return route.fulfill({ json: { accounts } });
        expect(url.searchParams.get('account_id')).toBe('9');
        return route.fulfill({
          json: {
            accounts,
            account: accounts[1],
            balances: [
              {
                kind: 'opening',
                bank: opening,
                firefly: { ...opening, amount: '79.99' },
                issues: ['amount_mismatch'],
                difference: '20.01'
              },
              {
                kind: 'closing',
                bank: closing,
                firefly: { ...closing, amount: '65.02' },
                issues: ['amount_mismatch'],
                difference: '-0.02'
              }
            ],
            balance_movement: {
              bank: '-35.00',
              firefly: '-14.97',
              currency: 'PLN',
              difference: '-20.03'
            },
            comparison: {
              rows: [
                {
                  ...matchingCurrency,
                  bank: [bank],
                  firefly: [],
                  amount: bank.amount,
                  status: 'missing',
                  reason: 'no_candidate'
                },
                {
                  ...matchingCurrency,
                  bank: [card],
                  firefly: [importedCard],
                  amount: card.amount,
                  status: 'confirmed',
                  reason: 'card_merchant'
                },
                {
                  ...matchingCurrency,
                  bank: [transfer],
                  firefly: [
                    { id: 19, date: '2026-09-12', description: 'Example transfer in Firefly' }
                  ],
                  amount: transfer.amount,
                  status: 'review',
                  reason: 'date_difference',
                  date_differences: [
                    { bank: transfer.booking_date, firefly: '2026-09-12', days: 1 }
                  ]
                },
                {
                  ...matchingCurrency,
                  bank: [],
                  firefly: [{ id: 17, date: bank.booking_date, description: 'Extra operation' }],
                  amount: bank.amount,
                  status: 'extra',
                  reason: 'no_candidate'
                },
                {
                  ...matchingCurrency,
                  bank: [repeated, repeated],
                  firefly: [
                    { ...importedRepeat, id: 20 },
                    { ...importedRepeat, id: 21 }
                  ],
                  amount: repeated.amount,
                  status: 'balanced_group',
                  reason: 'card_merchant'
                },
                {
                  ...matchingCurrency,
                  bank: [repeated, repeated],
                  firefly: [
                    { ...importedRepeat, id: 24 },
                    { ...importedRepeat, id: 25 }
                  ],
                  amount: repeated.amount,
                  status: 'balanced_group',
                  reason: 'generic_blik'
                },
                {
                  ...matchingCurrency,
                  bank: [repeated],
                  firefly: [{ ...importedRepeat, id: 26 }],
                  amount: repeated.amount,
                  status: 'balanced_group',
                  reason: 'generic_blik'
                },
                {
                  ...matchingCurrency,
                  bank: [repeated],
                  firefly: [
                    { ...importedRepeat, id: 22 },
                    { ...importedRepeat, id: 23 }
                  ],
                  amount: repeated.amount,
                  status: 'count_mismatch',
                  reason: 'card_merchant'
                }
              ],
              skipped_multipart: 0,
              skipped_invalid: 0,
              excluded_foreign_transfers: 0
            }
          }
        });
      }
      return route.fulfill({ json: {} });
    }
  );

  await page.goto('/tx/statement-review');
  const uploadInput = page.getByLabel('Alior statement PDF');
  await expect(uploadInput).toBeEnabled();
  await uploadInput.setInputFiles({
    name: 'synthetic.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.4')
  });
  await page.getByRole('button', { name: 'Review statement' }).click();
  await expect(page.getByRole('button', { name: 'Confirm account' })).toBeDisabled();
  await page.getByLabel('Firefly account', { exact: true }).selectOption('9');
  await page.getByRole('button', { name: 'Confirm account' }).click();
  await expect(page).toHaveURL(new RegExp(`preview_id=${id}&account_id=9`));
  await expect(
    page.getByRole('columnheader', { name: 'Difference (Alior − Firefly)' })
  ).toBeVisible();
  await expect(page.getByRole('row', { name: /Opening.*\+20\.01 PLN/ })).toBeVisible();
  await expect(page.getByRole('row', { name: /Closing.*-0\.02 PLN/ })).toBeVisible();
  await expect(
    page.getByRole('row', { name: /Change during period.*-35\.00 PLN.*-14\.97 PLN.*-20\.03 PLN/ })
  ).toBeVisible();
  await expect(
    page.getByRole('row', { name: /Missing operation.*PDF page 4.*Missing in Firefly/ })
  ).toBeVisible();
  await expect(page.getByRole('row', { name: /Extra operation.*Extra in Firefly/ })).toBeVisible();
  const status = page.getByRole('combobox', { name: 'Status', exact: true });
  await expect(status).toHaveValue('attention');
  await expect(page.getByRole('row', { name: /Confirmed pair|Group counts agree/ })).toHaveCount(0);
  await expect(
    page.getByRole('row', {
      name: /Example transfer in Firefly.*Review candidate.*Alior booking.*Firefly.*\+1 d/
    })
  ).toBeVisible();
  await expect(
    page.getByRole('row', {
      name: /Group count differs.*1 Alior.*2 Firefly.*Possible extra in Firefly \(1\)/
    })
  ).toHaveCount(1);

  await status.selectOption('all');
  await expect(
    page.getByRole('row', {
      name: /Example shop.*PDF page 5.*Transakcja kartą debetową, Example shop.*Confirmed pair.*Same card merchant/
    })
  ).toBeVisible();
  await expect(
    page.getByRole('row', { name: /Group counts agree.*Same card merchant.*2 Alior.*2 Firefly/ })
  ).toHaveCount(1);
  await expect(page.getByRole('row', { name: /Group counts agree.*Same BLIK type/ })).toHaveCount(
    2
  );

  await page.reload();
  await expect(page.getByRole('row', { name: /Missing operation/ })).toBeVisible();
  await expect(status).toHaveValue('attention');
  expect(uploads).toBe(1);

  expired = true;
  await page.reload();
  await expect(page.getByRole('alert')).toHaveText(
    'Preview expired or unavailable. Upload the PDF again.'
  );
  await expect(page.getByRole('heading', { name: 'Operations' })).toHaveCount(0);
});
