// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// @vitest-environment jsdom
/* Security audit 1202 review: POST /api/dashboard-cards/{id}/refresh accepts
 * only the prompt's owner or an admin, and GET /api/dashboard-cards marks each
 * card can_refresh for the caller. The dashboard offers Refresh only where the
 * route would accept it. */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import type { PinnedCard } from '../api/types/dashboard';
import { PinnedInsights } from '../views/dashboard/PinnedInsights';
import { dashboardStore } from '../views/dashboard/store';

let container: HTMLDivElement;
let root: Root;
const initial = dashboardStore.get();

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  dashboardStore.set(initial);
});

function renderCards(cards: PinnedCard[]) {
  dashboardStore.set({ ...initial, pinned: cards, pinnedErrors: {} });
  act(() => root.render(<PinnedInsights />));
}

function refreshButton(cardId: string) {
  return container.querySelector(`.pinned-card[data-card-id="${cardId}"] .pinned-card-refresh`);
}

describe('pinned card Refresh follows can_refresh', () => {
  it('hides Refresh on a card the caller may not refresh', () => {
    renderCards([
      { card_id: 'mine', title: 'Mine', can_refresh: true } as PinnedCard,
      { card_id: 'theirs', title: 'Theirs', can_refresh: false } as PinnedCard,
    ]);
    expect(refreshButton('mine')).not.toBeNull();
    expect(refreshButton('theirs')).toBeNull();
  });

  it('keeps Refresh when the server sends no can_refresh field', () => {
    renderCards([{ card_id: 'older', title: 'Older server' } as PinnedCard]);
    expect(refreshButton('older')).not.toBeNull();
  });
});
