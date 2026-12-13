import { expect, test } from '@playwright/test';
import { mockScreening } from './screening-fixture';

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
    date_from: '2026-08-30',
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
  const createAccount = {
    evidence: 'Counterparty: shop.example',
    new_account_name: 'shop.example',
    creation_group: 'shop.example'
  };
  const accounts = [
    { id: 8, name: 'First Firefly account' },
    { id: 9, name: 'Second Firefly account' }
  ];
  const closing = { amount: '65.00', date: '2026-09-30', currency: 'PLN' };
  const opening = { amount: '100.00', date: '2026-08-29', currency: 'PLN' };
  let uploads = 0;
  let clearRequests = 0;
  let previewLimitReached = false;
  let expired = false;
  let balancesMatch = false;
  let augustReads = 0;
  let septemberReads = 0;
  let comparisons = 0;
  let showPagedCorrections = false;
  const appliedCorrections = new Set<number>();
  const transferActions: Array<'convert' | 'mark'> = [];
  let releaseRetry = () => {};
  const retryResponse = new Promise<void>((resolve) => {
    releaseRetry = resolve;
  });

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
        if (previewLimitReached) {
          return route.fulfill({
            status: 429,
            json: { detail: 'Too many active statement previews.' }
          });
        }
        return route.fulfill({ status: 201, json: statement });
      }
      if (path === root && route.request().method() === 'DELETE') {
        clearRequests += 1;
        previewLimitReached = false;
        return route.fulfill({ json: { removed: 5 } });
      }
      if (path === `${root}/${id}`)
        return expired
          ? route.fulfill({ status: 404, json: { detail: 'Preview expired or unavailable.' } })
          : route.fulfill({ json: statement });
      if (path === `${root}/${id}/daily-balances`) {
        expect(url.searchParams.get('account_id')).toBe('9');
        const month = url.searchParams.get('month');
        expect(['2026-08-01', '2026-09-01']).toContain(month);
        if (month === '2026-08-01' && ++augustReads === 1) {
          return route.fulfill({
            status: 504,
            json: { detail: 'Timed out checking the Firefly account.' }
          });
        }
        const complete = month === '2026-09-01' && ++septemberReads > 1;
        if (complete) await retryResponse;
        return route.fulfill({
          json: {
            currency: 'PLN',
            days:
              month === '2026-08-01'
                ? [{ day: '2026-08-30', bank: '100.00', firefly: null, difference: null }]
                : [
                    { day: '2026-09-01', bank: '80.00', firefly: '79.99', difference: '0.01' },
                    {
                      day: '2026-09-02',
                      bank: '80.00',
                      firefly: complete ? '80.00' : null,
                      difference: complete ? '0.00' : null
                    },
                    { day: '2026-09-03', bank: '80.00', firefly: '80.02', difference: '-0.02' },
                    { day: '2026-09-04', bank: '80.00', firefly: '80.00', difference: '0.00' }
                  ]
          }
        });
      }
      if (path === `${root}/${id}/own-transfers`) {
        expect(route.request().method()).toBe('POST');
        const action = route.request().postDataJSON();
        expect(action.keep_id).toBe(28);
        if (action.duplicate_id) {
          expect(transferActions).toEqual(['convert']);
          expect(action.duplicate_id).toBe(29);
          transferActions.push('mark');
        } else {
          expect(transferActions).toEqual([]);
          transferActions.push('convert');
        }
        return route.fulfill({ json: { kept_id: 28, marked_id: action.duplicate_id ?? null } });
      }
      if (path.includes('/corrections/progress/')) {
        return route.fulfill({ json: { outcomes: [{ transaction_id: 143, status: 'applied' }] } });
      }
      if (path === `${root}/${id}/corrections`) {
        await new Promise((resolve) => setTimeout(resolve, 1500));
        expect(route.request().method()).toBe('POST');
        const { account_id, selections } = route.request().postDataJSON();
        expect(account_id).toBe(9);
        expect(selections).toEqual(
          Array.from({ length: 8 }, (_, index) => ({
            transaction_id: 143 + index,
            revision: 'a'.repeat(64),
            enrich_blik: false,
            add_mcc: true,
            create_expense_account: false,
            confirm_pair: false,
            confirm_name: false
          }))
        );
        const outcomes = selections.map(({ transaction_id }: { transaction_id: number }) => {
          if (transaction_id === 150) return { transaction_id, status: 'pending_verification' };
          appliedCorrections.add(transaction_id);
          return { transaction_id, status: 'applied' };
        });
        return route.fulfill({ json: { outcomes } });
      }
      if (path === `${root}/${id}/comparison`) {
        comparisons += 1;
        expect(route.request().method()).toBe('GET');
        if (!url.searchParams.has('account_id')) return route.fulfill({ json: { accounts } });
        expect(url.searchParams.get('account_id')).toBe('9');
        return route.fulfill({
          json: {
            accounts,
            account: accounts[1],
            firefly_url: 'https://firefly.example/ledger/',
            balances: [
              {
                kind: 'opening',
                bank: opening,
                firefly: balancesMatch ? opening : { ...opening, amount: '79.99' },
                issues: balancesMatch ? [] : ['amount_mismatch'],
                difference: balancesMatch ? '0.00' : '20.01'
              },
              {
                kind: 'closing',
                bank: closing,
                firefly: balancesMatch ? closing : { ...closing, amount: '65.02' },
                issues: balancesMatch ? [] : ['amount_mismatch'],
                difference: balancesMatch ? '0.00' : '-0.02'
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
                  reason: 'card_merchant',
                  proposals: {
                    transaction_id: 18,
                    page: 5,
                    counterparty: createAccount,
                    mcc: { tag: 'mcc-5812' }
                  }
                },
                {
                  ...matchingCurrency,
                  bank: [{ ...card, description: 'Card payment at Example Vending' }],
                  firefly: [{ ...importedCard, id: 31, description: 'Example Vending' }],
                  amount: card.amount,
                  status: 'confirmed',
                  reason: 'card_merchant',
                  proposals: {
                    transaction_id: 31,
                    page: 5,
                    counterparty: {
                      evidence: 'Counterparty: example vending',
                      allows_candidate_choice: true,
                      manual_reason: 'Matching Firefly accounts differ only in letter case.',
                      candidates: [
                        { id: 31, name: 'EXAMPLE VENDING' },
                        { id: 32, name: 'Example Vending' }
                      ]
                    }
                  }
                },
                {
                  ...matchingCurrency,
                  bank: [{ ...card, description: 'Card payment at Example Climb sp. z12345' }],
                  firefly: [{ ...importedCard, id: 32, description: 'Example Climb sp. z12345' }],
                  amount: card.amount,
                  status: 'confirmed',
                  reason: 'card_merchant',
                  proposals: {
                    transaction_id: 32,
                    page: 5,
                    counterparty: {
                      evidence: 'Counterparty: Example Climb sp. z12345',
                      creation_group: 'Example Climb',
                      new_account_name: 'Example Climb',
                      requires_name_confirmation: true,
                      manual_reason:
                        'The statement merchant name appears incomplete. Confirm the account name.'
                    }
                  }
                },
                {
                  ...matchingCurrency,
                  bank: [{ ...card, description: 'Card payment at Other Shop' }],
                  firefly: [{ ...importedCard, id: 30, counterparty_name: 'Current Shop' }],
                  amount: card.amount,
                  status: 'confirmed',
                  reason: 'card_merchant',
                  proposals: {
                    transaction_id: 30,
                    page: 5,
                    counterparty: {
                      evidence: 'Counterparty: Other Shop',
                      candidates: [{ id: 10, name: 'Other Shop' }],
                      has_existing_assignment: true,
                      manual_reason: 'The transaction already has a different counterparty.'
                    }
                  }
                },
                {
                  ...matchingCurrency,
                  bank: [transfer],
                  firefly: [
                    {
                      id: 19,
                      date: '2026-10-01',
                      description: 'Example transfer in Firefly',
                      type: 'transfer',
                      counterparty_name: 'Example recipient',
                      counterparty_account_suffixes: ['1234'],
                      notes: 'Invoice reference 17'
                    }
                  ],
                  amount: transfer.amount,
                  status: 'review',
                  reason: 'date_difference',
                  date_differences: [
                    { bank: transfer.booking_date, firefly: '2026-10-01', days: 20 }
                  ]
                },
                {
                  ...matchingCurrency,
                  bank: [
                    {
                      ...transfer,
                      description: 'BLIK phone transfer to Example Recipient',
                      counterparty_account: '11111111111111111111114321'
                    }
                  ],
                  firefly: [
                    { id: 27, date: transfer.booking_date, description: 'Przelew na telefon BLIK' }
                  ],
                  amount: transfer.amount,
                  status: 'review',
                  reason: 'unknown_counterparty',
                  proposals: {
                    transaction_id: 27,
                    page: 5,
                    counterparty: {
                      evidence: 'Counterparty: Example Recipient',
                      creation_group: 'Example Recipient',
                      new_account_name: 'Example Recipient',
                      requires_pair_confirmation: true
                    }
                  }
                },
                {
                  ...matchingCurrency,
                  bank: [],
                  firefly: [{ id: 17, date: bank.booking_date, description: 'Extra operation' }],
                  amount: '-20.000000000000',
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
                  reason: 'generic_blik',
                  proposals: {
                    transaction_id: 26,
                    page: 5,
                    blik: { evidence: 'Payment domain: shop.example', tag: 'blik_done' },
                    counterparty: createAccount
                  }
                },
                {
                  ...matchingCurrency,
                  bank: [repeated],
                  firefly: [{ ...importedRepeat, id: 33 }],
                  amount: repeated.amount,
                  status: 'balanced_group',
                  reason: 'generic_blik',
                  proposals: {
                    transaction_id: 33,
                    page: 5,
                    requires_blik_pair_confirmation: true,
                    blik: { evidence: 'Payment domain: portal.utility.example', tag: 'blik_done' },
                    counterparty: {
                      evidence: 'Payment domain: portal.utility.example',
                      creation_group: 'portal.utility.example',
                      new_account_name: 'portal.utility.example'
                    }
                  }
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
                },
                {
                  ...matchingCurrency,
                  bank: [{ ...transfer, description: 'PRZELEW KRAJOWY OBATEST0000000001' }],
                  firefly: [
                    { id: 28, date: transfer.booking_date, description: 'OBATEST0000000001' },
                    {
                      id: 29,
                      date: transfer.booking_date,
                      description: 'OBA topup from Jane Doe OBATEST0000000001'
                    }
                  ],
                  amount: transfer.amount,
                  status: 'count_mismatch',
                  reason: 'transfer_reference',
                  own_transfer: {
                    operation_key: 'transfer-key',
                    revision: 'transfer-revision',
                    source: { id: 9, name: 'Alior', number_suffix: '1111' },
                    destination: { id: 12, name: 'Credit card', number_suffix: '2222' },
                    candidates: [
                      {
                        id: 28,
                        date: transfer.booking_date,
                        description: 'First import',
                        type: transferActions.includes('convert') ? 'transfer' : 'withdrawal',
                        verified_transfer: transferActions.includes('convert'),
                        reconciled: false,
                        marked_duplicate: false,
                        evidence: 'Same transfer reference.'
                      },
                      {
                        id: 29,
                        date: transfer.booking_date,
                        description: 'Second import',
                        type: 'deposit',
                        verified_transfer: false,
                        reconciled: false,
                        marked_duplicate: transferActions.includes('mark'),
                        evidence: 'Same transfer reference.'
                      }
                    ]
                  }
                },
                ...(showPagedCorrections
                  ? Array.from({ length: 51 }, (_, index) => {
                      const id = 100 + index;
                      return {
                        ...matchingCurrency,
                        bank: [{ ...card, description: `Card payment ${id}` }],
                        firefly: [{ ...importedCard, id }],
                        amount: card.amount,
                        status: 'confirmed',
                        reason: 'card_merchant',
                        proposals: appliedCorrections.has(id)
                          ? undefined
                          : {
                              transaction_id: id,
                              page: 5,
                              revision: 'a'.repeat(64),
                              mcc: { tag: 'mcc-5812' }
                            }
                      };
                    })
                  : [])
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
  await expect(page.getByRole('heading', { name: 'Second Firefly account' })).toBeVisible();
  await expect(
    page.getByRole('heading', {
      name: 'Balances differ · 5 transaction exceptions · 1 uncertain counterparty'
    })
  ).toBeVisible();
  await expect(page.getByText('Opening balance difference', { exact: true })).toBeVisible();
  await expect(
    page.getByText('+20.01 PLN', { exact: true }).filter({ visible: true })
  ).toBeVisible();
  const dailyChart = page.getByRole('region', { name: 'Daily closing balances' });
  const balancesChart = dailyChart.getByRole('img', {
    name: 'Alior and Firefly daily closing balances'
  });
  const differenceChart = dailyChart.getByRole('img', {
    name: 'Daily balance difference between Alior and Firefly'
  });
  const retryBalances = dailyChart.getByRole('button', { name: 'Retry daily balances' });
  await expect(dailyChart.getByText('Timed out checking the Firefly account.')).toBeVisible();
  await retryBalances.click();
  await expect(balancesChart).toBeVisible();
  await expect(differenceChart).toHaveCount(0);
  await expect(dailyChart.getByText('August 2026')).toBeVisible();
  await dailyChart.getByRole('button', { name: 'Next month' }).click();
  await expect(dailyChart.getByText('September 2026')).toBeVisible();
  await expect(differenceChart).toBeVisible();
  const canvases = dailyChart.locator('canvas');
  await expect
    .poll(() =>
      canvases.evaluateAll(
        (elements: HTMLCanvasElement[]) =>
          elements.filter((element) => {
            const pixels = element
              .getContext('2d')
              ?.getImageData(0, 0, element.width, element.height).data;
            return pixels?.some((value, index) => index % 4 === 3 && value > 0);
          }).length
      )
    )
    .toBe(2);
  await expect(dailyChart.getByText('Firefly balance unavailable for 1 of 4 days.')).toBeVisible();
  await dailyChart.getByText('Daily balance values').click();
  await expect(
    dailyChart.getByRole('row', { name: /2026-09-01.*79[.,]99.*\+0[.,]01/ })
  ).toBeVisible();
  await expect(dailyChart.getByRole('row', { name: /2026-09-02.*Unavailable/ })).toBeVisible();
  await expect(dailyChart.getByRole('row', { name: /2026-09-03.*-0[.,]02/ })).toBeVisible();
  await expect(dailyChart.getByRole('row', { name: /2026-09-04.*0[.,]00$/ })).toBeVisible();
  const comparisonsBeforeRetry = comparisons;
  await retryBalances.click();
  try {
    await expect(retryBalances).toBeDisabled();
    await expect(differenceChart).toBeVisible();
    await expect(dailyChart.getByRole('row', { name: /2026-09-01.*79[.,]99/ })).toBeVisible();
  } finally {
    releaseRetry();
  }
  await expect(
    dailyChart.getByRole('row', { name: /2026-09-02.*80[.,]00.*0[.,]00$/ })
  ).toBeVisible();
  await expect(retryBalances).toHaveCount(0);
  expect(comparisons).toBe(comparisonsBeforeRetry);
  await dailyChart.getByText('Daily balance values').click();
  const balanceDetails = page.getByText('Balance details', { exact: true });
  const difference = page.getByRole('columnheader', { name: 'Difference (Alior − Firefly)' });
  await expect(difference).toBeHidden();
  await balanceDetails.click();
  await expect(difference).toBeVisible();
  await expect(page.getByRole('row', { name: /Closing.*-0\.02 PLN/ })).toBeVisible();
  await expect(
    page.getByRole('row', { name: /Change during period.*-35\.00 PLN.*-14\.97 PLN.*-20\.03 PLN/ })
  ).toBeVisible();
  await balanceDetails.click();

  const cards = page.getByRole('article');
  const attention = page.getByRole('button', { name: 'Needs attention (11)' });
  await expect(attention).toHaveAttribute('aria-pressed', 'true');
  await expect(cards).toHaveCount(11);
  await expect(cards.filter({ hasText: /Missing operation.*PDF page 4/ })).toHaveCount(1);
  const extra = cards.filter({ hasText: 'Extra operation' });
  await expect(extra.getByText('-20.00 PLN', { exact: true })).toBeVisible();
  await expect(cards.filter({ hasText: /Possible extra in Firefly \(1\)/ })).toHaveCount(1);
  const duplicate = cards.filter({
    has: page.getByRole('heading', { name: 'Possible duplicate in Firefly' })
  });
  await expect(duplicate).toContainText('Same transfer reference');
  await expect(duplicate).toContainText('1 Alior · 2 Firefly');
  await expect(
    duplicate.getByRole('link', { name: 'Open transaction #28 in Firefly' })
  ).toBeVisible();
  await expect(
    duplicate.getByRole('link', { name: 'Open transaction #29 in Firefly' })
  ).toBeVisible();

  const actionable = page.getByRole('checkbox', { name: 'Show only actionable operations' });
  await expect(actionable).not.toBeChecked();
  await actionable.check();
  await expect(extra).toHaveCount(0);
  await expect(cards.filter({ hasText: 'Missing operation' })).toHaveCount(0);
  await expect(duplicate.getByLabel('Firefly entry to keep')).toBeVisible();
  await expect(
    cards
      .filter({ has: page.getByRole('heading', { name: 'Proposed corrections for Firefly #33' }) })
      .getByRole('checkbox', { name: 'Confirm these entries are the same BLIK payment' })
  ).toBeVisible();
  await page.getByRole('button', { name: 'Missing (1)' }).click();
  await expect(page.getByText('No actionable operations in this view.')).toBeVisible();
  await actionable.uncheck();
  await expect(cards.filter({ hasText: 'Missing operation' })).toBeVisible();
  await attention.click();

  const comparisonsBeforeSelection = comparisons;
  const showAssigned = page.getByRole('checkbox', {
    name: 'Show suggested changes to assigned counterparties'
  });
  const existingAssignment = page.getByRole('heading', {
    name: 'Proposed corrections for Firefly #30'
  });
  await expect(showAssigned).not.toBeChecked();
  await expect(existingAssignment).toHaveCount(0);
  await page.getByRole('button', { name: 'Corrections (7)' }).click();
  await expect(cards).toHaveCount(7);
  const destination = page.getByRole('combobox', { name: 'Choose the destination account' });
  await expect(destination.getByRole('option', { name: 'EXAMPLE VENDING (#31)' })).toBeAttached();
  await expect(destination.getByRole('option', { name: 'Example Vending (#32)' })).toBeAttached();
  await expect(destination).toHaveValue('');
  await destination.selectOption('32');
  await expect(
    page.getByText('5 corrections selected. 1 new expense account for the selected transactions.')
  ).toBeVisible();
  const confirmName = page.getByRole('checkbox', {
    name: 'Create expense account “Example Climb”'
  });
  await expect(confirmName).not.toBeChecked();
  await confirmName.check();
  await expect(
    page.getByText('6 corrections selected. 2 new expense accounts for the selected transactions.')
  ).toBeVisible();
  await confirmName.uncheck();
  await destination.selectOption('31');
  await expect(destination).toHaveValue('31');
  await destination.selectOption('');
  const mcc = page.getByRole('checkbox', { name: 'Add tag mcc-5812' });
  await expect(page.getByText('PDF page 5 · MCC 5812')).toBeVisible();
  await expect(mcc).toBeChecked();
  await mcc.uncheck();
  const combined = cards.filter({
    has: page.getByRole('heading', { name: 'Proposed corrections for Firefly #26' })
  });
  await expect(combined).toContainText('PDF page 5 · Payment domain: shop.example');
  await expect(combined.getByRole('checkbox', { name: 'Enrich BLIK transaction' })).toBeChecked();
  const create = page.getByRole('checkbox', { name: 'Create expense account “shop.example”' });
  await expect(create).toHaveCount(2);
  await expect(create.nth(0)).toBeChecked();
  await expect(create.nth(1)).toBeChecked();
  await expect(
    page.getByText('3 corrections selected. 1 new expense account for the selected transactions.')
  ).toBeVisible();
  const manualBlik = cards.filter({
    has: page.getByRole('heading', { name: 'Proposed corrections for Firefly #33' })
  });
  const confirmPair = manualBlik.getByRole('checkbox', {
    name: 'Confirm these entries are the same BLIK payment'
  });
  const enrich = manualBlik.getByRole('checkbox', { name: 'Enrich BLIK transaction' });
  const assign = manualBlik.getByRole('checkbox', {
    name: 'Create expense account “portal.utility.example”'
  });
  await expect(confirmPair).not.toBeChecked();
  await expect(enrich).toBeDisabled();
  await expect(assign).toBeDisabled();
  await confirmPair.check();
  await expect(enrich).not.toBeChecked();
  await expect(assign).not.toBeChecked();
  await enrich.check();
  await assign.check();
  await expect(
    page.getByText('5 corrections selected. 2 new expense accounts for the selected transactions.')
  ).toBeVisible();
  await confirmPair.uncheck();
  await expect(enrich).not.toBeChecked();
  await expect(assign).not.toBeChecked();
  await expect(enrich).toBeDisabled();
  await expect(assign).toBeDisabled();
  await showAssigned.check();
  await expect(page.getByRole('button', { name: 'Corrections (8)' })).toBeVisible();
  await expect(existingAssignment).toBeVisible();
  await expect(
    page.getByText('The transaction already has a different counterparty.')
  ).toBeVisible();
  await showAssigned.uncheck();
  await expect(existingAssignment).toHaveCount(0);
  await expect(combined.getByRole('checkbox', { name: 'Enrich BLIK transaction' })).toBeChecked();
  await expect(mcc).not.toBeChecked();
  await expect(destination).toHaveValue('');
  expect(comparisons).toBe(comparisonsBeforeSelection);

  await page.getByRole('button', { name: 'Different date (1)' }).click();
  await expect(cards).toHaveCount(1);
  await expect(cards.first()).toContainText('Firefly date outside statement period');
  const fireflyColumn = cards.getByRole('heading', { name: 'Firefly', exact: true }).locator('..');
  await expect(fireflyColumn).toContainText('· Transfer');
  await expect(fireflyColumn).toContainText('Counterparty Example recipient');
  await expect(fireflyColumn).toContainText('Counterparty account •••• 1234');
  await expect(fireflyColumn).toContainText('Notes Invoice reference 17');

  await page.getByRole('button', { name: 'Uncertain counterparty (1)' }).click();
  await expect(cards).toHaveCount(1);
  await expect(cards.first()).toContainText('Booking date and amount match');
  await expect(cards.first()).toContainText('4321');
  await expect(fireflyColumn).toContainText('Counterparty account unavailable');
  await expect(cards.first()).not.toContainText('11111111111111111111114321');
  await expect(page.getByRole('link', { name: 'Open transaction #27 in Firefly' })).toHaveAttribute(
    'href',
    'https://firefly.example/ledger/transactions/show/27'
  );
  const confirmPhoneTransfer = cards.getByRole('checkbox', {
    name: 'Create expense account “Example Recipient”'
  });
  await expect(confirmPhoneTransfer).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Apply selected corrections' })).toHaveCount(0);
  await cards
    .getByRole('checkbox', {
      name: 'Confirm these entries are the same BLIK payment'
    })
    .check();
  await expect(confirmPhoneTransfer).not.toBeChecked();
  await confirmPhoneTransfer.check();
  await expect(
    page.getByText('1 correction selected. 1 new expense account for the selected transactions.')
  ).toBeVisible();
  expect(comparisons).toBe(comparisonsBeforeSelection);

  await page.getByRole('button', { name: 'Matched (7)' }).click();
  await expect(cards).toHaveCount(7);
  await expect(cards.filter({ hasText: 'Current Shop' })).toBeVisible();
  await expect(existingAssignment).toHaveCount(0);
  await expect(cards.filter({ hasText: 'Same BLIK type' })).toHaveCount(2);
  await expect(
    cards
      .filter({ hasText: 'Same BLIK type' })
      .filter({ hasText: '2 Alior · 2 Firefly · -10.00 PLN each' })
  ).toHaveCount(1);

  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  const cardSources = cards.first().getByRole('heading', { name: /^(Alior|Firefly)$/ });
  const [alior, firefly] = await Promise.all([
    cardSources.nth(0).boundingBox(),
    cardSources.nth(1).boundingBox()
  ]);
  expect(firefly!.y).toBeGreaterThan(alior!.y);

  await attention.click();
  const ownTransfer = page.getByRole('region', { name: 'Own-account transfer' });
  await expect(ownTransfer).toContainText('Alior (•••• 1111) → Credit card (•••• 2222)');
  await expect(ownTransfer.getByRole('button', { name: 'Mark #29 as duplicate' })).toHaveCount(0);
  await ownTransfer.getByRole('combobox', { name: 'Firefly entry to keep' }).selectOption('28');
  await ownTransfer.getByRole('button', { name: 'Convert to transfer' }).click();
  await expect(page.getByText('Verified transfer #28.')).toBeVisible();
  const transferChoice = ownTransfer.getByRole('combobox', { name: 'Firefly entry to keep' });
  await expect(transferChoice).toHaveValue('28');
  await transferChoice.selectOption('');
  await expect(ownTransfer.getByRole('button', { name: 'Mark #29 as duplicate' })).toHaveCount(0);
  await transferChoice.selectOption('28');
  await ownTransfer.getByRole('button', { name: 'Mark #29 as duplicate' }).click();
  await expect(
    ownTransfer.getByText('This entry still affects the balance.', { exact: false })
  ).toBeVisible();
  expect(transferActions).toEqual(['convert', 'mark']);

  balancesMatch = true;
  await page.reload();
  await expect(
    page.getByRole('heading', { name: /Balances match · 5 transaction exceptions/ })
  ).toBeVisible();
  await expect(cards.filter({ hasText: 'Missing operation' })).toBeVisible();
  await expect(attention).toHaveAttribute('aria-pressed', 'true');
  await expect(destination).toHaveValue('');
  await expect(mcc).toBeChecked();
  expect(uploads).toBe(1);

  showPagedCorrections = true;
  await page.reload();
  await page.getByRole('button', { name: 'Corrections (58)' }).click();
  const selectPage = page.getByRole('checkbox', { name: 'Select all corrections on this page' });
  const applyPage = page.getByRole('button', { name: 'Apply selected corrections' });
  await expect(cards).toHaveCount(50);
  await expect(selectPage).toBeChecked();
  await selectPage.uncheck();
  await expect(applyPage).toBeDisabled();
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await expect(cards).toHaveCount(8);
  await expect(selectPage).toBeChecked();
  await expect(page.getByText('8 corrections selected.')).toBeVisible();
  await selectPage.uncheck();
  await expect(
    cards.getByRole('checkbox', { name: 'Add tag mcc-5812', checked: false })
  ).toHaveCount(8);
  await selectPage.check();
  await expect(
    cards.getByRole('checkbox', { name: 'Add tag mcc-5812', checked: true })
  ).toHaveCount(8);
  await applyPage.click();
  const progress = page.getByRole('dialog', { name: 'Applying corrections' });
  await expect(progress).toBeVisible();
  await expect(progress.getByText('1 of 8 transactions processed')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(progress).toBeVisible();
  await expect(progress).not.toBeVisible();
  const outcomes = page.getByRole('region', { name: 'Correction results' });
  await expect(outcomes.getByText('Firefly #143 · Applied')).toBeVisible();
  await expect(outcomes.getByText('Firefly #150 · Pending verification')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Corrections (51)' })).toBeVisible();

  previewLimitReached = true;
  await uploadInput.setInputFiles({
    name: 'synthetic.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.4')
  });
  const reviewStatement = page.getByRole('button', { name: 'Review statement' });
  await reviewStatement.click();
  await expect(page.getByRole('alert')).toHaveText('Too many active statement previews.');
  const clearPreviews = page.getByRole('button', { name: 'Clear my previews' });
  const clearDialog = page.getByRole('dialog', { name: 'Clear your statement previews?' });
  await clearPreviews.click();
  await clearDialog.getByRole('button', { name: 'Cancel' }).click();
  expect(clearRequests).toBe(0);
  await clearPreviews.click();
  await clearDialog.getByRole('button', { name: 'Clear previews' }).click();
  await expect(page.getByText('Cleared 5 statement previews.')).toBeVisible();
  await expect(page).toHaveURL(/\/tx\/statement-review$/);
  await expect(page.getByRole('heading', { name: 'Operations' })).toHaveCount(0);
  expect(clearRequests).toBe(1);
  await reviewStatement.click();
  await expect(page).toHaveURL(new RegExp(`preview_id=${id}`));
  expect(uploads).toBe(3);

  expired = true;
  await page.reload();
  await expect(page.getByRole('alert')).toHaveText(
    'Preview expired or unavailable. Upload the PDF again.'
  );
  await expect(page.getByRole('heading', { name: 'Operations' })).toHaveCount(0);
});

test('manually pairs part of a group, unpairs it and uses the normal corrections flow', async ({
  page
}) => {
  await mockScreening(page);
  const previewId = 'a67ffaa6-ec36-4839-9e45-41913e0461b0';
  const root = `/api/reconciliation/alior/previews/${previewId}`;
  const account = { id: 9, name: 'Alior account' };
  const bank = ['First merchant', 'Second merchant'].map((description, i) => ({
    booking_date: '2026-09-11',
    operation_date: '2026-09-10',
    description,
    amount: '-18.00',
    running_balance: String(100 - (i + 1) * 18),
    page: 5
  }));
  const firefly = ['Firefly entry A', 'Firefly entry B'].map((description, i) => ({
    id: i + 21,
    description,
    date: '2026-09-11',
    type: 'withdrawal'
  }));
  const statement = {
    id: previewId,
    expires_at: new Date(Date.now() + 1800_000).toISOString(),
    account: '11111111111111111111111111',
    currency: 'PLN',
    date_from: '2026-09-01',
    date_to: '2026-09-30',
    opening_balance: '100.00',
    closing_balance: '64.00',
    operations: bank
  };
  const pair = { operation_index: 1, transaction_id: 21, revision: 'a'.repeat(64) };
  const confirmedPair = { ...pair, proof: 'e'.repeat(64) };
  const renewedPair = { ...pair, revision: 'c'.repeat(64), proof: 'd'.repeat(64) };
  let applied = false;
  let writes = 0;
  await page.route(
    (url) => url.pathname.startsWith(root),
    async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === root) return route.fulfill({ json: statement });
      if (url.pathname.endsWith('/daily-balances')) {
        return route.fulfill({ json: { currency: 'PLN', days: [] } });
      }
      if (url.pathname.endsWith('/comparison')) {
        const manual = route.request().method() === 'POST';
        const activePair = applied ? renewedPair : confirmedPair;
        if (manual) {
          expect(route.request().postDataJSON()).toEqual({
            account_id: 9,
            manual_pairs: [applied ? renewedPair : pair]
          });
        }
        const group = {
          currency: 'PLN',
          amount: '-18.00',
          status: 'balanced_group',
          reason: 'generic_blik',
          bank: manual ? [bank[0]] : bank,
          firefly: manual ? [firefly[1]] : firefly,
          pairing: {
            operation_indices: manual ? [0] : [0, 1],
            revisions: manual ? { 22: 'b'.repeat(64) } : { 21: pair.revision, 22: 'b'.repeat(64) }
          }
        };
        const rows = manual
          ? [
              {
                currency: 'PLN',
                amount: '-18.00',
                status: 'confirmed',
                reason: 'manual_pair',
                bank: [bank[1]],
                firefly: [firefly[0]],
                manual_pair: activePair,
                proposals: applied
                  ? null
                  : {
                      transaction_id: 21,
                      page: 5,
                      revision: 'f'.repeat(64),
                      mcc: { tag: 'mcc-5999' }
                    }
              },
              group
            ]
          : [group];
        return route.fulfill({
          json: {
            account,
            accounts: [account],
            firefly_url: 'https://firefly.example/ledger',
            comparison: {
              rows: [
                ...rows,
                {
                  currency: 'PLN',
                  amount: '-20.00',
                  status: 'balanced_group',
                  reason: 'generic_blik',
                  bank: [{ ...bank[0], description: 'BLIK - incomplete domain' }],
                  firefly: [{ ...firefly[0], id: 35 }],
                  proposal_review: 'The BLIK payment domain is incomplete or unreadable.'
                },
                {
                  currency: 'PLN',
                  amount: '-18.00',
                  status: 'confirmed',
                  reason: 'card_merchant',
                  bank: [{ ...bank[0], description: 'Unrelated card payment' }],
                  firefly: [{ ...firefly[0], id: 33 }],
                  proposals: {
                    transaction_id: 33,
                    page: 5,
                    revision: 'd'.repeat(64),
                    mcc: { tag: 'mcc-5812' }
                  }
                }
              ],
              skipped_invalid: 0,
              skipped_multipart: 0
            }
          }
        });
      }
      if (url.pathname.includes('/corrections/progress/')) {
        return route.fulfill({ json: { outcomes: [] } });
      }
      if (url.pathname.endsWith('/corrections')) {
        const body = route.request().postDataJSON();
        expect(body.manual_pairs).toEqual([confirmedPair]);
        expect(body.selections).toEqual([
          {
            transaction_id: 21,
            revision: 'f'.repeat(64),
            enrich_blik: false,
            add_mcc: true,
            confirm_pair: false,
            create_expense_account: false,
            confirm_name: false
          }
        ]);
        writes += 1;
        applied = true;
        return route.fulfill({
          json: {
            outcomes: [{ transaction_id: 21, status: 'applied', updated_manual_pair: renewedPair }]
          }
        });
      }
      return route.fulfill({ json: {} });
    }
  );

  await page.goto(`/tx/statement-review?preview_id=${previewId}&account_id=9`);
  const group = page.getByRole('article').filter({ hasText: 'Group counts agree' });
  const match = page.getByRole('article').filter({ hasText: 'Manually matched pair' });
  const selectSecond = group.getByLabel('Firefly match for Alior entry 2');
  const unrelated = page.getByRole('checkbox', { name: 'Add tag mcc-5812' });
  await expect(unrelated).toBeChecked();
  const domainReview = page.getByText('The BLIK payment domain is incomplete or unreadable.');
  await expect(domainReview).toBeVisible();
  await page.getByRole('checkbox', { name: 'Show only actionable operations' }).check();
  await expect(domainReview).toHaveCount(0);
  await unrelated.uncheck();
  await group.getByRole('button', { name: 'Match manually' }).click();
  await selectSecond.selectOption('21');
  await expect(
    group.getByLabel('Firefly match for Alior entry 1').locator('option[value="21"]')
  ).toBeDisabled();
  await group.getByRole('button', { name: 'Confirm selected pairs' }).click();
  await expect(match).toContainText('Second merchant');
  await expect(
    match.getByRole('link', { name: 'Open transaction #21 in Firefly' })
  ).toHaveAttribute('href', 'https://firefly.example/ledger/transactions/show/21');
  await expect(group).toContainText('First merchant');
  await expect(group).not.toContainText('Second merchant');
  await expect(unrelated).not.toBeChecked();
  expect(writes).toBe(0);

  await match.getByRole('button', { name: 'Unpair entries' }).click();
  await expect(match).toHaveCount(0);
  await expect(unrelated).not.toBeChecked();
  await expect(group).toContainText('Second merchant');
  await group.getByRole('button', { name: 'Match manually' }).click();
  await selectSecond.selectOption('21');
  await group.getByRole('button', { name: 'Confirm selected pairs' }).click();
  await expect(match.getByRole('checkbox', { name: 'Add tag mcc-5999' })).toBeChecked();
  await page.getByRole('button', { name: 'Apply selected corrections' }).click();
  await expect(page.getByRole('region', { name: 'Correction results' })).toContainText('Applied');
  await expect(match.getByRole('button', { name: 'Unpair entries' })).toBeEnabled();
  await expect(unrelated).not.toBeChecked();
  expect(writes).toBe(1);
});
