"""Regression checks for the shared UI shell and issue #28 layout cleanup."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Issue28UIFoundationTests(unittest.TestCase):
    def read(self, relative: str) -> str:
        return (ROOT / relative).read_text(encoding="utf-8")

    def test_main_pages_use_the_same_header_partial(self):
        for name in ("index.html", "decks.html", "deck_view.html", "vending.html",
                     "admin.html", "analytics.html", "preferences.html", "search_guide.html",
                     "server_info.html"):
            with self.subTest(template=name):
                self.assertIn("{% include '_app_header.html' %}", self.read(f"templates/{name}"))

    def test_header_has_consistent_navigation_and_active_page_support(self):
        header = self.read("templates/_app_header.html")
        for endpoint in ("index", "decks_page", "vending_view", "analytics_page",
                         "search_guide", "preferences_page", "admin_page", "server_info_page"):
            with self.subTest(endpoint=endpoint):
                self.assertIn(f"url_for('{endpoint}')", header)
        self.assertIn('aria-current="page"', header)
        self.assertIn("url_for('logout')", header)

    def test_shared_header_is_sticky_and_server_info_is_admin_only_navigation(self):
        header = self.read("templates/_app_header.html")
        css = self.read("static/app.css")
        self.assertIn("url_for('server_info_page')", header)
        self.assertIn("position: sticky", css)
        self.assertIn("top: 0", css)
        self.assertIn("@app.get(\"/admin/server-info\")", self.read("app.py"))

    def test_inventory_grid_is_artwork_first_with_per_card_price(self):
        source = self.read("templates/index.html")
        self.assertIn('class="card-art-trigger"', source)
        self.assertIn('class="tile-price-badge"', source)
        self.assertIn("item.calculated_unit_price", source)
        self.assertIn("cardDetailPriceHistoryChart", source)
        self.assertIn('id="oracleTcgplayerLink"', source)
        self.assertNotIn('<div class="tile-body">', source)
        self.assertNotIn('class="meta-row"', source)

    def test_inventory_transfer_actions_are_grouped_inside_the_control_panel(self):
        source = self.read("templates/index.html")
        panel_start = source.index('class="inventory-control-panel"')
        actions_start = source.index('class="page-actions-bar inventory-page-actions"')
        toolbar_start = source.index('class="toolbar"')
        self.assertLess(panel_start, actions_start)
        self.assertLess(actions_start, toolbar_start)
        self.assertIn('class="inventory-transfer-menu"', source[panel_start:toolbar_start])
        self.assertIn("Import / Export", source[panel_start:toolbar_start])
        self.assertIn("Export ManaBox CSV", source[panel_start:toolbar_start])

    def test_grid_and_list_views_are_mutually_exclusive(self):
        source = self.read("templates/index.html")
        self.assertIn(
            '    </section>\n    {% else %}\n    <section class="table-card">',
            source,
        )
        self.assertEqual(source.count("{% if view == 'grid' %}"), 3)

    def test_superbar_is_open_on_desktop_and_collapses_on_small_screens(self):
        header = self.read("templates/_app_header.html")
        self.assertIn('id="siteNavMenu" open', header)
        self.assertIn("smallScreen.matches", header)
        for label in ("Inventory", "Decks", "Vending", "Collection analytics", "Search guide", "Administration", "Server info"):
            with self.subTest(label=label):
                self.assertIn(f">{label}</a>", header)

    def test_grid_sizing_card_details_mode_and_image_zoom_are_available(self):
        source = self.read("templates/index.html")
        css = self.read("static/app.css")
        self.assertIn('id="gridCardSize"', source)
        self.assertIn("cardscanner-grid-card-size", source)
        self.assertIn('id="cardDetailMode"', source)
        self.assertIn('option value="sidebar"', source)
        self.assertIn('option value="popup"', source)
        self.assertIn("openImage(activeOracleImageUrl", source)
        self.assertIn('data-display-mode="sidebar"', css)
        self.assertIn('data-display-mode="popup"', css)

    def test_card_details_are_docked_and_inventory_reflows_without_modal_backdrop(self):
        source = self.read("templates/index.html")
        css = self.read("static/app.css")
        self.assertIn('<aside id="oracleDialog"', source)
        self.assertIn('id="inventoryResultsLayout"', source)
        self.assertIn('id="cardDetailBackdrop"', source)
        self.assertIn("function closeOraclePanel()", source)
        self.assertNotIn("oracleDialog.showModal()", source)
        self.assertIn("main.inventory-page-layout.has-card-details", css)
        self.assertIn('data-display-mode="sidebar"', css)

    def test_docked_inspector_spans_the_inventory_page_and_animates_in(self):
        source = self.read("templates/index.html")
        css = self.read("static/app.css")
        self.assertIn('<main id="inventoryPageLayout"', source)
        self.assertIn("inventoryPageLayout.classList.toggle('has-card-details'", source)
        self.assertIn("updateInventoryHeaderOffset()", source)
        self.assertIn("window.requestAnimationFrame", source)
        self.assertIn("window.setTimeout", source)
        self.assertIn("margin-right: var(--inventory-inspector-width)", css)
        self.assertIn("top: var(--inventory-header-offset, 54px)", css)
        self.assertIn("bottom: 0", css)
        self.assertIn("transform: translateX(22px)", css)
        self.assertIn("transition: margin-right var(--inventory-panel-motion)", css)
        self.assertIn("prefers-reduced-motion: reduce", css)

    def test_card_details_support_face_switching_rotation_and_zoom(self):
        source = self.read("templates/index.html")
        card_info = self.read("postgres/postgres_card_info.py")
        self.assertIn('id="oracleFaceControls"', source)
        self.assertIn("setOracleFace(index)", source)
        self.assertIn("oracleRotateRight", source)
        self.assertIn("openImage(activeOracleImageUrl", source)
        self.assertIn('"faces": faces', card_info)
        self.assertIn("face_image.image_uri", card_info)

    def test_inventory_price_trends_use_last_two_saved_prices(self):
        app = self.read("app.py")
        pg_history = self.read("postgres/postgres_price_history.py")
        inventory = self.read("templates/index.html")
        self.assertIn("def _calculate_price_trend", app)
        self.assertIn("ROW_NUMBER()", app)
        self.assertIn("fetch_latest_price_trends", pg_history)
        self.assertIn("price-trend-indicator", inventory)
        self.assertIn("trend-up", self.read("static/app.css"))
        self.assertIn("trend-down", self.read("static/app.css"))
        self.assertIn("trend-flat", self.read("static/app.css"))

    def test_server_status_is_separated_from_inventory(self):
        inventory = self.read("templates/index.html")
        server_info = self.read("templates/server_info.html")
        self.assertNotIn("Last price sync:", inventory)
        self.assertNotIn("Scanner API:", inventory)
        self.assertIn("Last price sync", server_info)
        self.assertIn("Scanner API", server_info)

    def test_self_service_password_change_is_in_preferences(self):
        preferences = self.read("templates/preferences.html")
        admin = self.read("templates/admin.html")
        app = self.read("app.py")
        self.assertIn("url_for('change_password')", preferences)
        self.assertNotIn("Admin password", admin)
        self.assertIn('@app.post("/account/password")', app)
        self.assertIn('@login_required\n@audited("password_change")\ndef change_password', app)

    def test_theme_selector_is_only_rendered_on_preferences_page(self):
        script = self.read("static/theme.js")
        self.assertIn("data-theme-select", script)
        self.assertNotIn("querySelector('.topbar')", script)
        self.assertNotIn("insertBefore", script)
        for name in ("index.html", "decks.html", "deck_view.html", "vending.html", "admin.html"):
            with self.subTest(template=name):
                self.assertNotIn("data-theme-select", self.read(f"templates/{name}"))
        self.assertIn("data-theme-select", self.read("templates/preferences.html"))

    def test_inventory_summary_values_move_to_analytics(self):
        source = self.read("templates/index.html")
        self.assertNotIn("mobile-summary-menu", source)
        self.assertNotIn("owner_totals.items()", source)
        self.assertNotIn("Collection analytics", source)
        self.assertIn("url_for('analytics_page')", self.read("templates/_app_header.html"))

    def test_inventory_owns_the_manual_add_workflow(self):
        inventory = self.read("templates/index.html")
        admin = self.read("templates/admin.html")
        self.assertIn('id="openManualAdd"', inventory)
        self.assertIn('id="manualAddDialog"', inventory)
        self.assertIn("url_for('manual_add')", inventory)
        self.assertNotIn("Add Card Manually", admin)
        self.assertIn("Catalog search aliases", admin)

    def test_deck_import_form_is_collapsed_above_full_width_deck_list(self):
        source = self.read("templates/decks.html")
        self.assertIn('<details class="deck-import-disclosure admin-panel">', source)
        self.assertIn('<section class="admin-panel stored-decks-panel">', source)
        self.assertIn("deck-dashboard-grid", source)


    def test_deck_workspace_supports_separate_card_details_and_selection(self):
        source = self.read("templates/deck_view.html") + self.read("templates/_card_inspector.html")
        inventory = self.read("templates/index.html")
        self.assertIn('data-deck-view="grid"', source)
        self.assertIn('data-deck-view="list"', source)
        self.assertIn('data-deck-card-select', source)
        self.assertIn('id="deckContextEmpty"', source)
        self.assertIn('id="deckContextSelection"', source)
        self.assertIn('id="deckBulkForm"', source)
        self.assertIn('data-card-details-open', source)
        self.assertIn('id="deckCardInspector"', source)
        self.assertNotIn("card_detail=item.scryfall_id", source)
        self.assertIn("deckRequestedCardId", inventory)

    def test_deck_workspace_mobile_context_drawer_and_proxy_states_are_present(self):
        source = self.read("templates/deck_view.html")
        css = self.read("static/app.css")
        for state in ("none", "wanted", "proxied"):
            with self.subTest(state=state):
                self.assertIn(state, source)
        self.assertIn('id="deckContextMobileToggle"', source)
        self.assertIn("deck-context-panel.is-expanded", css)
        self.assertIn("translateY(calc(100% - 58px))", css)
        self.assertIn("safe-area-inset-bottom", css)
        self.assertIn('id="deckProxyFilter"', source)
        self.assertIn("deck_proxy_csv", source)


    def test_deck_cards_open_shared_details_in_place_and_hide_neutral_proxy_badge(self):
        source = self.read("templates/deck_view.html") + self.read("templates/_card_inspector.html")
        inspector = self.read("static/deck-card-inspector.js")
        css = self.read("static/app.css")
        self.assertIn('data-card-details-open', source)
        self.assertIn('id="deckCardInspector"', source)
        self.assertIn('id="deckCardInspectorBackdrop"', source)
        self.assertIn("api/card-info/", inspector)
        self.assertIn("api/card-rulings/", inspector)
        self.assertIn("openCardDetailPriceHistory", inspector)
        self.assertIn("api/card-rulings/", inspector)
        self.assertIn(".deck-card-inspector.oracle-dialog", css)
        app = self.read("app.py")
        self.assertIn('item["price"] = price_row.get(normalize_finish(item.get("finish")))', app)
        self.assertNotIn('<span class="deck-proxy-status none">No proxy status</span>', source)
        self.assertNotIn('Proxy wanted</span>', source)
        self.assertIn('Already proxied', source)
        self.assertIn('To be proxied', source)
        self.assertIn('class="deck-proxy-status wanted"', source)
        proxy_filter = source.split('id="deckProxyFilter"', 1)[1].split("</select>", 1)[0]
        self.assertNotIn('value="none"', proxy_filter)


    def test_deck_inventory_source_chips_open_owner_and_deck_details(self):
        source = self.read("templates/deck_view.html") + self.read("templates/_card_inspector.html")
        inspector = self.read("static/deck-card-inspector.js")
        css = self.read("static/app.css")
        self.assertIn('data-sources="{{ item.sources|tojson|forceescape }}"', source)
        self.assertIn('data-source-filter="other-deck"', source)
        self.assertIn('data-source-filter="other-owner"', source)
        self.assertIn('id="deckInspectorInventoryPanel"', source)
        self.assertIn('data-inspector-source-filter="other-deck"', source)
        self.assertIn('data-inspector-source-filter="other-owner"', source)
        self.assertIn("source.deck_name", inspector)
        self.assertIn("source.owner", inspector)
        self.assertIn("source.location", inspector)
        self.assertIn('id="oracleImageZoomTrigger"', source)
        self.assertIn('id="deckCardImageZoomDialog"', source)
        self.assertIn('id="deckCardLargeImage"', source)
        self.assertIn("openEnlargedArtwork", inspector)
        self.assertIn("imageZoomDialog.showModal()", inspector)
        self.assertIn("closeImageZoomButton", inspector)
        self.assertIn(".card-image-zoom-trigger", css)
        self.assertIn("cursor:zoom-in", css)
        self.assertIn(".deck-inspector-image-placeholder[hidden]", css)
        self.assertIn("backdrop-filter:none", css)

    def test_vending_uses_the_shared_card_details_sidebar(self):
        source = self.read("templates/vending.html")
        self.assertIn("deck-card-inspector.js", source)
        self.assertIn("data-card-inspector-card", source)
        self.assertIn("data-card-details-open", source)
        self.assertIn("include '_card_inspector.html'", source)
        self.assertNotIn('id="vendorOracleDialog"', source)

    def test_deck_workspace_shows_color_coded_inventory_sources_on_cards(self):
        source = self.read("templates/deck_view.html")
        css = self.read("static/app.css")
        self.assertIn('class="deck-source-legend deck-workspace-availability-legend"', source)
        self.assertIn('class="deck-availability-sources"', source)
        for field in ("item.assigned", "item.free_available", "item.other_deck_available",
                      "item.other_people_available", "item.missing"):
            with self.subTest(field=field):
                self.assertIn(field, source)
        for state in ("current", "free", "other-deck", "other-owner", "missing"):
            with self.subTest(state=state):
                self.assertIn(f'deck-availability-chip {state}', source)
                self.assertIn(f'.deck-availability-chip.{state}', css)
        self.assertIn('title="{% for source in item.sources', source)
        self.assertNotIn('<details class="deck-allocation-details">', source)

        inspector = self.read("templates/_card_inspector.html")
        script = self.read("static/deck-card-inspector.js")
        self.assertIn('id="deckInspectorInventoryPanel"', inspector)
        self.assertIn('id="deckInspectorInventoryList"', inspector)
        self.assertIn('id="deckInspectorAllocationSummary"', inspector)
        self.assertIn("renderAllocationSummary", script)
        self.assertIn("refreshDeckAfterMove", script)
        self.assertIn("fetch(form.action", script)

    def test_deck_dashboard_keeps_all_import_options_and_exposes_format(self):
        source = self.read("templates/decks.html")
        self.assertIn('name="source_url"', source)
        self.assertIn('name="deck_file"', source)
        self.assertIn('name="deck_text"', source)
        self.assertIn("Archidekt", source)
        self.assertIn("Moxfield", source)
        self.assertIn('name="deck_format"', source)
        self.assertIn("deck-format-pill", source)

    def test_price_history_curves_are_smooth_and_preserve_missing_gaps(self):
        history = self.read("static/price-history.js")
        self.assertIn("Fritsch-Carlson", history)
        self.assertIn("flushRun()", history)
        self.assertIn("path += " + chr(96) + "C ", history)
        self.assertNotIn("path += " + chr(96) + "H ", history)

    def test_analytics_history_loader_hides_the_loading_panel_after_success(self):
        template = self.read("templates/analytics.html")
        css = self.read("static/app.css")
        script = self.read("static/analytics.js")
        self.assertIn(".analytics-empty-chart[hidden] { display:none !important; }", css)
        self.assertIn("analytics.js', v='39.27.0'", template)
        self.assertIn("historyController.abort()", script)
        self.assertIn("signal: historyController.signal", script)
        self.assertIn("state.hidden = true", script)

    def test_card_price_history_cancels_old_requests_and_clears_old_series(self):
        history = self.read("static/price-history.js")
        self.assertIn("historyController.abort()", history)
        self.assertIn("inlineHistoryController.abort()", history)
        self.assertIn("if (thisRequest !== historyRequest) return;", history)
        self.assertIn("if (requestId !== inlineHistoryRequest) return;", history)
        self.assertIn("cache: 'no-store'", history)
        self.assertIn("inlineHistorySeries = []", history)

    def test_server_info_uses_precise_safe_diagnostic_states(self):
        app = self.read("app.py")
        template = self.read("templates/server_info.html")
        for state in ("not_configured", "not_yet_run", "stale", "failed", "healthy", "disabled"):
            with self.subTest(state=state):
                self.assertIn(f'"{state}"', app)
        for section in ("database", "catalog", "prices", "scanner", "notifications", "snapshots"):
            with self.subTest(section=section):
                self.assertIn(f"diagnostics.{section}", template)
        self.assertIn("_server_database_diagnostic", app)
        self.assertIn("_server_scanner_diagnostic", app)
        self.assertIn("_server_snapshot_diagnostic", app)
        self.assertIn("if catalog_success is None and not catalog_failed:", app)
        self.assertIn('catalog_success = catalog_meta.get("synced_at")', app)
        self.assertNotIn("last_error }}", template)
        self.assertNotIn("DISCORD_WEBHOOK_URL }}", template)
        self.assertIn("state-{{ diagnostics.", template)


    def test_search_guide_documents_supported_local_operators(self):
        guide = self.read("templates/search_guide.html")
        for operator in ("set:", "cn:", "name:", "t:", "o:", "c:g", "r&gt;=", "is:foil",
                         "owner:", "loc:", "deck:", "vending:", "art:", "otag:",
                         "order:", "direction:"):
            with self.subTest(operator=operator):
                self.assertIn(operator, guide)
        self.assertIn("not the full Scryfall search engine", guide)

    def test_search_guide_examples_are_generic(self):
        guide = self.read("templates/search_guide.html")
        self.assertIn("Sample Collector", guide)
        self.assertIn("Sample Deck", guide)

    def test_analytics_uses_owner_scoped_history_api_and_daily_snapshot_charts(self):
        route = self.read("app.py")
        template = self.read("templates/analytics.html")
        snapshot_backend = self.read("postgres/collection_snapshots.py")
        inventory = self.read("postgres/postgres_inventory.py")
        script = self.read("static/analytics.js")
        self.assertIn("owner_totals.get(person_name)", route)
        self.assertIn("row[\"person_id\"]", route)
        self.assertIn("int(row[\"person_id\"]) != person_id", route)
        self.assertIn('@app.get("/api/analytics/history")', route)
        self.assertIn('username=username', route)
        self.assertIn('range_key=request.args.get("range", "1y")', route)
        self.assertIn('Cache-Control', route)
        self.assertIn("person_id = int(account", snapshot_backend)
        self.assertIn("WHERE scope = 'collection' AND person_id = ?", snapshot_backend)
        self.assertIn("i.person_id AS person_id", inventory)
        self.assertIn("GROUP BY", inventory)
        self.assertIn('data-analytics-range="1y"', template)
        self.assertIn('id="analyticsCombinedChart"', template)
        self.assertIn('id="analyticsPersonalChart"', template)
        self.assertIn("renderChart", script)
        self.assertIn("payload.stale", script)
        self.assertIn("payload.combined_complete", script)
        self.assertIn("missing days are not estimated", script)
        self.assertNotIn("owner_totals.items()", template)

    def test_analytics_historical_values_are_not_reconstructed_from_price_history(self):
        template = self.read("templates/analytics.html")
        backend = self.read("postgres/collection_snapshots.py")
        self.assertIn("Daily PostgreSQL collection valuation snapshots", backend)
        self.assertIn("not a reconstruction from individual card price history", template)
        self.assertIn("Earlier values are not backfilled", template)


    def test_card_detail_price_history_is_full_width_resizable_and_expandable(self):
        template = self.read("templates/index.html")
        css = self.read("static/app.css")
        history = self.read("static/price-history.js")
        self.assertIn('id="cardDetailResizeHandle"', template)
        self.assertIn('id="cardDetailHistoryExpanded"', template)
        self.assertIn('id="cardDetailExpandedPriceHistoryChart"', template)
        self.assertIn('id="cardDetailPriceHistoryChart" viewBox="0 0 820 360" role="group"', template)
        self.assertIn('id="cardDetailExpandedPriceHistoryChart" viewBox="0 0 820 360" role="group"', template)
        self.assertIn('id="priceHistoryChart" viewBox="0 0 820 360" role="group"', template)
        self.assertIn("card-detail-history-panel", css)
        self.assertIn("--inventory-inspector-width", css)
        self.assertIn(".history-expanded-dialog", css)
        self.assertIn("pointerdown", template)
        self.assertIn("ArrowLeft", template)
        self.assertIn("refreshExpandedCardHistory", history)
        self.assertIn("card-detail-expanded-range", history)
        self.assertIn("pointTitle", history)
        self.assertIn("function attachHistoryChartInteraction", history)
        self.assertIn("addEventListener('pointermove'", history)
        self.assertIn("aria-valuetext", history)
        self.assertIn("event.key === 'ArrowLeft'", history)
        self.assertIn("event.key === 'Home'", history)
        self.assertIn("event.key === 'End'", history)


if __name__ == "__main__":
    unittest.main()
