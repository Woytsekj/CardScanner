-- Deck workspace metadata. Existing rows are retained with neutral defaults.
ALTER TABLE app.decklists
    ADD COLUMN format TEXT;

ALTER TABLE app.deck_cards
    ADD COLUMN proxy_status TEXT NOT NULL DEFAULT 'none';

ALTER TABLE app.deck_cards
    ADD CONSTRAINT deck_cards_proxy_status_check
    CHECK (proxy_status IN ('none', 'wanted', 'proxied'));

COMMENT ON COLUMN app.deck_cards.proxy_status IS
    'Deck-only proxy intent/state: none, wanted, or proxied. This never represents or changes physical inventory allocation.';

COMMENT ON COLUMN app.decklists.format IS
    'Optional user-visible deck format label; importing or editing this field does not affect permissions or allocation.';
