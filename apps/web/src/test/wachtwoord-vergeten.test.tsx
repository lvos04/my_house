import { afterEach, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { FakeWebSocket, mockApi, newClient } from './helpers';

const NIEUW = 'nieuw-wachtwoord-123'; // gitleaks:allow - fictief proefwachtwoord van het lokale formulier

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  FakeWebSocket.reset();
});

function start(recover: () => { status?: number; body?: unknown }) {
  vi.stubGlobal('WebSocket', FakeWebSocket);
  const calls = mockApi((method, url) => {
    if (url.endsWith('/auth/status')) return { body: { setup_required: false, user: null } };
    if (url.endsWith('/auth/recover') && method === 'POST') return recover();
    return undefined;
  });
  render(<App client={newClient()} />);
  return calls;
}

async function invullen(gebruiker: ReturnType<typeof userEvent.setup>, herhaal = NIEUW) {
  await gebruiker.click(await screen.findByRole('button', { name: 'Wachtwoord vergeten?' }));
  expect(screen.getByRole('heading', { name: 'Wachtwoord vergeten' })).toBeTruthy();
  expect(screen.getByText('python -IB -m shc_allinone.herstelcode')).toBeTruthy();
  await gebruiker.type(screen.getByLabelText('Herstelcode'), 'ABCD-EFGH-JKLM-NPQR');
  await gebruiker.type(screen.getByLabelText('Nieuw wachtwoord'), NIEUW);
  await gebruiker.type(screen.getByLabelText('Herhaal nieuw wachtwoord'), herhaal);
  await gebruiker.click(screen.getByRole('button', { name: 'Wachtwoord instellen' }));
}

it('stelt met de herstelcode een nieuw wachtwoord in en keert terug naar inloggen', async () => {
  const calls = start(() => ({ body: { sessions_ended: 2, phones_revoked: 1 } }));
  await invullen(userEvent.setup());
  expect(await screen.findByText(/Je wachtwoord is ingesteld/)).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Inloggen' })).toBeTruthy();
  const post = calls.find((c) => c.method === 'POST' && c.url.endsWith('/auth/recover'));
  expect(post?.body).toEqual({ code: 'ABCD-EFGH-JKLM-NPQR', new_password: NIEUW });
});

it('toont de fout van de server en controleert de herhaling vooraf', async () => {
  const calls = start(() => ({
    status: 401,
    body: { detail: { code: 'recovery_invalid', message: 'De herstelcode klopt niet of is verlopen. Maak zo nodig een nieuwe.' } },
  }));
  const gebruiker = userEvent.setup();
  await invullen(gebruiker, 'iets-anders-12345');
  expect((await screen.findByRole('alert')).textContent).toBe('De wachtwoorden komen niet overeen.');
  expect(calls.some((c) => c.url.endsWith('/auth/recover'))).toBe(false);
  await gebruiker.clear(screen.getByLabelText('Herhaal nieuw wachtwoord'));
  await gebruiker.type(screen.getByLabelText('Herhaal nieuw wachtwoord'), NIEUW);
  await gebruiker.click(screen.getByRole('button', { name: 'Wachtwoord instellen' }));
  expect(await screen.findByText(/De herstelcode klopt niet of is verlopen/)).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Wachtwoord vergeten' })).toBeTruthy();
});
