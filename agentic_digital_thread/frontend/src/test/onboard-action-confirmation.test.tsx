// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// @vitest-environment jsdom
/* The onboarding chat's confirmation card (security audit 1202, 03/F8): a
 * destructive chat action (removing or re-provisioning a system) waits on
 * the user's own Confirm. The `confirmation` SSE event adds the card;
 * Confirm and Cancel call the onboard-gated routes and show the answer. */
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { obCancelAction, obConfirmAction, obStreamChat } from '../views/onboard/chat';
import { ActionConfirmation } from '../views/onboard/components/ObFlow';
import {
  appendActionConfirmation,
  flowStore,
  resetToWelcome,
  startWizard,
  type ActionConfirmationCard,
  type FlowEntry,
} from '../views/onboard/flow-store';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const CARD: ActionConfirmationCard = {
  action_id: 'a1b2',
  kind: 'remove_system',
  system_id: 'erp',
  system_name: 'ERP',
  title: 'Remove ERP',
  detail: 'Removes ERP completely.',
  confirm_label: 'Remove',
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function entry(id: number): Extract<FlowEntry, { kind: 'actionConfirmation' }> {
  const found = flowStore.get().entries.find((e) => e.id === id);
  if (!found || found.kind !== 'actionConfirmation') throw new Error('no card');
  return found;
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  resetToWelcome();
  startWizard();
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('onboarding chat confirmation card', () => {
  it('adds the card from the confirmation SSE event', async () => {
    const sse =
      `event: confirmation\ndata: ${JSON.stringify(CARD)}\n\n` +
      'event: done\ndata: {"text": "waiting"}\n\n';
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(sse, { headers: { 'Content-Type': 'text/event-stream' } })),
    );
    const sink = { reset: vi.fn(), setMd: vi.fn(), setError: vi.fn() };
    await obStreamChat(
      { step: '', system_id: 'erp', data: {}, message: 'remove erp', history: [] },
      sink,
    );
    const cards = flowStore.get().entries.filter((e) => e.kind === 'actionConfirmation');
    expect(cards).toHaveLength(1);
    expect(cards[0]).toMatchObject({ kind: 'actionConfirmation', status: 'pending', card: CARD });
  });

  it('confirms through the onboard route and shows what the action answered', async () => {
    const id = appendActionConfirmation(CARD);
    const fetchMock = vi.fn(async () =>
      jsonResponse({
        status: 'confirmed',
        message: 'Removing ERP. This takes a few minutes.',
        // The tool result's message is written for the model: never shown.
        result: { status: 'removing', message: 'Tell the user, then call reset_system again.' },
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    await obConfirmAction(id, CARD.action_id);
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/onboard/actions/a1b2/confirm',
      expect.objectContaining({ method: 'POST' }),
    );
    expect(entry(id)).toMatchObject({
      status: 'confirmed',
      resultText: 'Removing ERP. This takes a few minutes.',
    });
  });

  it('shows a refused confirm (already used or expired) as failed', async () => {
    const id = appendActionConfirmation(CARD);
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse({ status: 'already_confirmed', detail: 'This confirmation was already used.' }, 409),
      ),
    );
    await obConfirmAction(id, CARD.action_id);
    expect(entry(id).status).toBe('failed');
    expect(entry(id).resultText).toContain('already used');
  });

  it('cancels through the onboard route', async () => {
    const id = appendActionConfirmation(CARD);
    const fetchMock = vi.fn(async () => jsonResponse({ status: 'cancelled' }));
    vi.stubGlobal('fetch', fetchMock);
    await obCancelAction(id, CARD.action_id);
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/onboard/actions/a1b2/cancel',
      expect.objectContaining({ method: 'POST' }),
    );
    expect(entry(id)).toMatchObject({ status: 'cancelled' });
  });

  it('renders the system, what will be deleted, Confirm and Cancel', () => {
    const id = appendActionConfirmation(CARD);
    act(() => root.render(createElement(ActionConfirmation, { entry: entry(id) })));
    expect(container.textContent).toContain('Remove ERP');
    expect(container.textContent).toContain('Removes ERP completely.');
    const labels = [...container.querySelectorAll('button')].map((b) => b.textContent);
    expect(labels).toEqual(['Remove', 'Cancel']);
  });

  it('hides the buttons once the card is answered', () => {
    const id = appendActionConfirmation(CARD);
    const done = { ...entry(id), status: 'cancelled' as const, resultText: 'Cancelled.' };
    act(() => root.render(createElement(ActionConfirmation, { entry: done })));
    expect(container.querySelectorAll('button')).toHaveLength(0);
    expect(container.textContent).toContain('Cancelled.');
  });
});
