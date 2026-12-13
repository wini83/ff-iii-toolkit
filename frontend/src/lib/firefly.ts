import type { components } from '#lib/api/schema.js';

export type FireflyAccountRef = components['schemas']['SimplifiedAccountRef'];

export function fireflyTransactionLink(base: string | null | undefined, id: number) {
  if (!base) return;
  try {
    const url = new URL(base);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return;
    url.pathname = `${url.pathname.replace(/\/$/, '')}/transactions/show/${id}`;
    url.search = '';
    url.hash = '';
    return url.href;
  } catch {
    return;
  }
}

export function formatFireflyAccount(account: FireflyAccountRef | null | undefined): string {
  if (!account) return '-';

  const name = account.name.trim() || `Account #${account.id}`;
  const meta: string[] = [];

  if (account.type) {
    meta.push(account.type);
  }

  const iban = account.iban?.trim();
  if (iban) {
    meta.push(iban);
  }

  return meta.length > 0 ? `${name} (${meta.join(' · ')})` : name;
}
