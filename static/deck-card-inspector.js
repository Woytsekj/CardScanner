(() => {
  const panel = document.getElementById('deckCardInspector');
  const backdrop = document.getElementById('deckCardInspectorBackdrop');
  if (!panel || !backdrop) return;

  const byId = id => document.getElementById(id);
  const image = byId('oracleCardImage');
  const imagePlaceholder = byId('oracleCardImagePlaceholder');
  const imageZoomTrigger = byId('oracleImageZoomTrigger');
  const imageZoomDialog = byId('deckCardImageZoomDialog');
  const enlargedImage = byId('deckCardLargeImage');
  const enlargedCaption = byId('deckCardLargeImageCaption');
  const closeImageZoomButton = byId('closeDeckCardImageZoom');
  const title = byId('oracleTitle');
  const subtitle = byId('oracleSubtitle');
  const typeLine = byId('oracleTypeLine');
  const manaCost = byId('oracleManaCost');
  const oracleText = byId('oracleText');
  const faceControls = byId('oracleFaceControls');
  const rulingsSection = byId('oracleRulingsSection');
  const rulingsCount = byId('oracleRulingsCount');
  const rulingsList = byId('oracleRulingsList');
  const legalities = byId('oracleLegalities');
  const artTags = byId('oracleArtTags');
  const oracleTags = byId('oracleOracleTags');
  const updated = byId('oracleUpdated');
  const status = byId('oracleStatus');
  const tcgLink = byId('oracleTcgplayerLink');
  const printingLine = byId('oraclePrintingLine');
  const collectionLine = byId('oracleCollectionLine');
  const unitPrice = byId('oracleUnitPrice');
  const closeButton = byId('closeDeckCardInspector');
  const rotateLeft = byId('oracleRotateLeft');
  const rotateRight = byId('oracleRotateRight');
  const rotateReset = byId('oracleRotateReset');
  const sourcePanel = byId('deckInspectorInventoryPanel');
  const sourceList = byId('deckInspectorInventoryList');
  const moveStatus = byId('deckInspectorMoveStatus');
  const allocationSummary = byId('deckInspectorAllocationSummary');
  let activeSourceRecords = [];
  let activeDeckCardElement = null;
  let activeSourceFilter = 'all';
  let moveInProgress = false;

  let requestSequence = 0;
  let activeScryfallId = '';
  let loadedRulingsId = '';
  let activeFaces = [];
  let activeRotation = 0;
  let lastTrigger = null;
  const dockLayout = document.querySelector('main.inventory-page-layout');
  const narrowScreen = window.matchMedia('(max-width: 760px)');

  function setDocked(docked, cardElement) {
    if (!dockLayout) return;
    document.querySelectorAll('[data-card-inspector-card].is-active').forEach(card => card.classList.remove('is-active'));
    dockLayout.classList.toggle('has-card-details', docked && !narrowScreen.matches);
    if (!docked || !cardElement) return;
    cardElement.classList.add('is-active');
    // The grid reflows as the panel opens, so keep the chosen card in view.
    window.setTimeout(() => cardElement.scrollIntoView({block: 'nearest'}), 320);
  }

  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, character => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[character]));

  function updateHeaderOffset() {
    const header = document.querySelector('.app-topbar');
    const height = header ? Math.ceil(header.getBoundingClientRect().height) : 54;
    document.documentElement.style.setProperty('--inventory-header-offset', height + 'px');
  }

  function setImage(url, alt) {
    if (!image) return;
    if (!url) {
      image.removeAttribute('src');
      image.hidden = true;
      if (imageZoomTrigger) imageZoomTrigger.hidden = true;
      if (imagePlaceholder) {
        imagePlaceholder.hidden = false;
        imagePlaceholder.textContent = 'No card artwork available';
      }
      return;
    }
    image.alt = alt || '';
    image.hidden = false;
    if (imageZoomTrigger) imageZoomTrigger.hidden = false;
    if (imagePlaceholder) imagePlaceholder.hidden = true;
    image.onerror = () => {
      image.hidden = true;
      if (imageZoomTrigger) imageZoomTrigger.hidden = true;
      if (imagePlaceholder) {
        imagePlaceholder.hidden = false;
        imagePlaceholder.textContent = 'Card artwork could not be loaded';
      }
    };
    image.src = url;
  }

  function openEnlargedArtwork() {
    if (!image || image.hidden || !imageZoomDialog || !enlargedImage) return;
    const source = image.currentSrc || image.src;
    if (!source) return;
    enlargedImage.src = source;
    enlargedImage.alt = image.alt || title.textContent || 'Card artwork';
    enlargedImage.style.transform = 'rotate(' + activeRotation + 'deg)';
    if (enlargedCaption) enlargedCaption.textContent = enlargedImage.alt;
    if (!imageZoomDialog.open) imageZoomDialog.showModal();
  }

  function closeEnlargedArtwork() {
    if (imageZoomDialog?.open) imageZoomDialog.close();
  }

  function setRotation(value) {
    activeRotation = ((value % 360) + 360) % 360;
    if (image) {
      image.style.transform = 'rotate(' + activeRotation + 'deg)';
      image.classList.toggle('is-rotated', Math.abs(activeRotation % 180) === 90);
    }
  }

  function setFace(index) {
    const face = activeFaces[index];
    if (!face) return;
    if (face.image_url) setImage(face.image_url, face.name || title.textContent);
    faceControls.querySelectorAll('[data-oracle-face]').forEach(button => {
      button.classList.toggle('active', Number(button.dataset.oracleFace) === index);
    });
    typeLine.textContent = face.type_line || '';
    manaCost.textContent = face.mana_cost || '';
    oracleText.textContent = face.oracle_text || 'No oracle text.';
    setRotation(0);
  }

  function renderFaces(faces) {
    activeFaces = Array.isArray(faces) ? faces.filter(face => face && face.image_url) : [];
    faceControls.innerHTML = '';
    faceControls.hidden = activeFaces.length < 2;
    activeFaces.forEach((face, index) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'button secondary' + (index === 0 ? ' active' : '');
      button.dataset.oracleFace = String(index);
      button.textContent = index === 0 ? 'Front' : (index === 1 ? 'Back' : (face.name || 'Face ' + (index + 1)));
      button.addEventListener('click', () => setFace(index));
      faceControls.appendChild(button);
    });
    if (activeFaces.length) setFace(0);
  }

  function renderTags(container, tags, kind) {
    const values = Array.isArray(tags) ? tags : [];
    container.innerHTML = values.length
      ? values.map(tag => '<span class="oracle-tag-chip ' + kind + '">' + escapeHtml(tag) + '</span>').join('')
      : '<span class="subtle">No tags available.</span>';
  }

  function renderInventorySources(records, filter = 'all', show = true) {
    if (!sourcePanel || !sourceList) return;
    activeSourceRecords = Array.isArray(records) ? records : [];
    if (!show) {
      sourcePanel.hidden = true;
      sourceList.innerHTML = '';
      return;
    }
    sourcePanel.hidden = false;
    const knownFilters = new Set(['all', 'current', 'free', 'other-deck', 'other-owner']);
    const selectedFilter = knownFilters.has(filter) ? filter : 'all';
    sourcePanel.querySelectorAll('[data-inspector-source-filter]').forEach(button => {
      const active = button.dataset.inspectorSourceFilter === selectedFilter;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    const visible = selectedFilter === 'all'
      ? activeSourceRecords
      : activeSourceRecords.filter(source => source && source.status === selectedFilter);
    const labels = {
      current: 'Assigned to this deck',
      free: 'Owner’s free pool',
      'other-deck': 'Owner’s other deck',
      'other-owner': 'Another owner’s collection'
    };
    if (!visible.length) {
      sourceList.innerHTML = '<div class="subtle">No copies match this source filter. Check another filter or add the card to inventory.</div>';
      return;
    }
    sourceList.innerHTML = visible.map(source => {
      const quantity = Math.max(0, Number(source.quantity || 0));
      const allocated = Math.max(0, Number(source.allocated || 0));
      const owner = escapeHtml(source.owner || 'Unknown owner');
      const deckName = escapeHtml(source.deck_name || 'Free pool / unassigned');
      const location = escapeHtml(source.location || 'Location not set');
      const printing = [
        source.set_code ? String(source.set_code).toUpperCase() : '',
        source.collector_number ? '#' + source.collector_number : '',
        source.finish ? String(source.finish).replace(/^./, c => c.toUpperCase()) : ''
      ].filter(Boolean).join(' · ');
      const allocation = allocated
        ? '<span class="deck-inspector-source-allocation">' + allocated + ' copy/copies counted toward this deck</span>'
        : '';
      const inventoryId = Number(source.inventory_id);
      const moveUrl = panel.dataset.moveUrl || '';
      const canMove = panel.dataset.deckEditable === '1'
        && source.can_move === true
        && Number.isSafeInteger(inventoryId)
        && inventoryId > 0
        && quantity > 0
        && Boolean(moveUrl);
      const csrfMeta = document.querySelector('meta[name="csrf-token"]');
      const csrfToken = csrfMeta ? csrfMeta.content : '';
      const fuzzy = panel.dataset.fuzzy === '1' ? '1' : '0';
      const moveLabel = source.status === 'other-deck' ? 'Move here' : 'Assign here';
      const confirmation = source.status === 'other-deck'
        ? 'Move this copy from ' + (source.deck_name || 'another deck') + ' into this deck?'
        : 'Assign this free-pool copy to this deck?';
      const moveForm = canMove
        ? '<form method="post" action="' + escapeHtml(moveUrl) + '" class="deck-source-move-form deck-inspector-move-form" data-confirm="' + escapeHtml(confirmation) + '">' +
          '<input type="hidden" name="csrf_token" value="' + escapeHtml(csrfToken) + '">' +
          '<input type="hidden" name="inventory_id" value="' + inventoryId + '">' +
          '<input type="hidden" name="deck_card_id" value="' + escapeHtml(activeDeckCardElement?.dataset.cardId || '') + '">' +
          '<input type="hidden" name="fuzzy" value="' + fuzzy + '">' +
          '<label class="deck-inspector-move-quantity">Copies<input class="deck-source-quantity" type="number" name="quantity" min="1" max="' + quantity + '" value="1" aria-label="Copies to move"></label>' +
          '<button class="button secondary deck-source-action" type="submit">' + moveLabel + '</button></form>'
        : '';
      return '<article class="deck-inspector-source-row source-' + escapeHtml(source.status || '') + '">' +
        '<div class="deck-inspector-source-row-heading"><strong>' + quantity + ' × ' +
        escapeHtml(title.textContent || 'Card') + '</strong><span class="deck-source-badge">' +
        escapeHtml(labels[source.status] || source.status_label || 'Inventory copy') + '</span></div>' +
        '<div class="deck-inspector-source-meta"><span><strong>Owner:</strong> ' + owner +
        '</span><span><strong>Deck:</strong> ' + deckName +
        '</span><span><strong>Storage:</strong> ' + location +
        '</span><span><strong>Printing:</strong> ' + escapeHtml(printing || 'Printing not recorded') +
        '</span></div>' + allocation + moveForm + '</article>';
    }).join('');
  }

  function renderAllocationSummary(data, isDeckCard) {
    if (!allocationSummary) return;
    if (!isDeckCard) {
      allocationSummary.hidden = true;
      allocationSummary.innerHTML = '';
      return;
    }
    const entries = [
      ['Required', data.required],
      ['Assigned', data.assigned],
      ['Free', data.freeAvailable],
      ['Other decks', data.otherDeckAvailable],
      ['Other owners', data.otherPeopleAvailable],
      ['Need', data.missing]
    ];
    allocationSummary.innerHTML = entries.map(([label, raw]) => {
      const value = Math.max(0, Number(raw || 0));
      return '<div><span>' + escapeHtml(label) + '</span><strong>' + value + '</strong></div>';
    }).join('');
    allocationSummary.hidden = false;
  }

  function formatRulingDate(value) {
    const match = String(value || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!match) return 'Date unavailable';
    return new Intl.DateTimeFormat(undefined, {
      year: 'numeric', month: 'short', day: 'numeric'
    }).format(new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  }

  function renderRulings(payload) {
    const rulings = Array.isArray(payload.rulings) ? payload.rulings : [];
    rulingsCount.textContent = rulings.length + (rulings.length === 1 ? ' ruling' : ' rulings');
    if (!rulings.length) {
      rulingsList.innerHTML = '<div class="subtle">Scryfall currently lists no rulings for this card.</div>';
    } else {
      const sourceNames = { wotc: 'Wizards of the Coast', scryfall: 'Scryfall' };
      rulingsList.innerHTML = rulings.map(ruling => {
        const sourceKey = String(ruling.source || '').toLowerCase();
        const source = sourceNames[sourceKey] || (sourceKey ? sourceKey.toUpperCase() : 'Unknown source');
        return '<article class="oracle-ruling"><div class="oracle-ruling-meta"><strong>' +
          escapeHtml(formatRulingDate(ruling.published_at)) + '</strong><span>' +
          escapeHtml(source) + '</span></div><p class="oracle-ruling-text">' +
          escapeHtml(ruling.comment) + '</p></article>';
      }).join('');
    }
    if (payload.warning) {
      rulingsList.insertAdjacentHTML('beforeend',
        '<div class="subtle oracle-rulings-warning">' + escapeHtml(payload.warning) + '</div>');
    }
  }

  async function loadRulings(sid) {
    if (!sid || loadedRulingsId === sid) return;
    rulingsCount.textContent = 'Loading…';
    rulingsList.innerHTML = '<div class="subtle">Loading card rulings…</div>';
    try {
      const response = await fetch('/api/card-rulings/' + encodeURIComponent(sid));
      const payload = await response.json().catch(() => ({}));
      if (activeScryfallId !== sid) return;
      if (!response.ok || !payload.success) {
        rulingsCount.textContent = 'Unavailable';
        rulingsList.textContent = payload.error || 'Could not load rulings.';
        return;
      }
      renderRulings(payload);
      loadedRulingsId = sid;
    } catch (_) {
      if (activeScryfallId !== sid) return;
      rulingsCount.textContent = 'Unavailable';
      rulingsList.textContent = 'Could not load rulings.';
    }
  }

  function closeInspector() {
    if (panel.hidden) return;
    setDocked(false);
    requestSequence += 1;
    panel.classList.remove('is-visible');
    panel.setAttribute('aria-hidden', 'true');
    backdrop.hidden = true;
    window.setTimeout(() => {
      if (!panel.classList.contains('is-visible')) panel.hidden = true;
    }, 240);
    if (lastTrigger && document.contains(lastTrigger)) lastTrigger.focus({preventScroll: true});
  }

  async function openInspector(trigger) {
    const cardElement = trigger.closest('[data-card-inspector-card], [data-deck-card]');
    if (!cardElement) return;
    const data = cardElement.dataset;
    const sid = String(data.scryfallId || '').trim();
    const name = data.cardName || 'Selected card';
    const tcg = String(data.tcgplayerId || '').trim();
    const imageUrl = data.imageUrl || (sid
      ? 'https://cards.scryfall.io/normal/front/' + sid[0] + '/' + sid[1] + '/' + sid + '.jpg'
      : '');
    const requestId = ++requestSequence;

    lastTrigger = trigger;
    closeEnlargedArtwork();
    activeScryfallId = sid;
    loadedRulingsId = '';
    activeFaces = [];
    title.textContent = name;
    subtitle.textContent = sid ? 'Loading cached card information…' : 'No Scryfall printing is linked to this deck entry.';
    printingLine.textContent = [data.setCode, data.collectorNumber ? '#' + data.collectorNumber : '', data.finish].filter(Boolean).join(' · ') || 'Printing details unavailable';
    collectionLine.textContent = data.category && data.category !== 'Vending'
      ? 'Deck requirement: ' + (data.required || '1') + ' · ' + data.category
      : [
          data.owner ? 'Owner: ' + data.owner : '',
          data.quantity ? 'Qty ' + data.quantity : '',
          data.location ? 'Storage: ' + data.location : ''
        ].filter(Boolean).join(' · ') || 'Collection details unavailable';
    unitPrice.textContent = data.price
      ? 'Per-card price: $' + Number(data.price).toFixed(2)
      : 'Per-card price unavailable';
    if (tcg) {
      tcgLink.href = 'https://www.tcgplayer.com/product/' + encodeURIComponent(tcg);
      tcgLink.hidden = false;
    } else {
      tcgLink.href = '#';
      tcgLink.hidden = true;
    }

    typeLine.textContent = '';
    manaCost.textContent = '';
    oracleText.textContent = '';
    legalities.innerHTML = '';
    artTags.innerHTML = '';
    oracleTags.innerHTML = '';
    updated.textContent = '';
    status.textContent = '';
    faceControls.innerHTML = '';
    faceControls.hidden = true;
    rulingsSection.open = false;
    rulingsCount.textContent = sid ? 'Expand to load' : 'Unavailable';
    rulingsList.textContent = sid ? 'Expand to load this card’s rulings.' : 'No Scryfall ID is available for this printing.';
    setImage(imageUrl, name);
    setRotation(0);
    let sourceRecords = [];
    try {
      sourceRecords = JSON.parse(data.sources || '[]');
    } catch (_) {
      sourceRecords = [];
    }
    const isDeckCard = cardElement.matches('[data-deck-card]');
    activeDeckCardElement = isDeckCard ? cardElement : null;
    activeSourceFilter = trigger.dataset.sourceFilter || 'all';
    renderAllocationSummary(data, isDeckCard);
    renderInventorySources(sourceRecords, activeSourceFilter, isDeckCard || Boolean(trigger.dataset.sourceFilter));
    if (moveStatus) {
      moveStatus.hidden = true;
      moveStatus.textContent = '';
      moveStatus.classList.remove('error');
    }


    updateHeaderOffset();
    setDocked(true, cardElement);
    panel.dataset.displayMode = 'sidebar';
    panel.hidden = false;
    panel.setAttribute('aria-hidden', 'false');
    backdrop.hidden = false;
    window.requestAnimationFrame(() => {
      panel.classList.add('is-visible');
      closeButton.focus({preventScroll: true});
    });

    if (typeof window.openCardDetailPriceHistory === 'function') {
      window.openCardDetailPriceHistory(tcg, name);
    }
    if (!sid) return;

    try {
      const response = await fetch('/api/card-info/' + encodeURIComponent(sid));
      const payload = await response.json().catch(() => ({}));
      if (requestId !== requestSequence) return;
      if (!response.ok || !payload.success) {
        subtitle.textContent = 'Card artwork is available, but cached Oracle details are unavailable for this printing.';
        status.textContent = payload.error || 'No cached metadata is available for this printing.';
        return;
      }
      const card = payload.card || {};
      subtitle.textContent = [
        card.colors ? 'Colors: ' + card.colors : '',
        card.layout || ''
      ].filter(Boolean).join(' · ');
      typeLine.textContent = card.type_line || '';
      manaCost.textContent = card.mana_cost || '';
      oracleText.textContent = card.oracle_text || 'No Oracle text is available.';
      renderFaces(card.faces || []);
      renderTags(artTags, card.art_tags, 'art');
      renderTags(oracleTags, card.oracle_tags, 'oracle');

      const legal = card.legalities || {};
      const labels = Object.keys(legal).sort((a, b) => a.localeCompare(b));
      legalities.innerHTML = labels.map(key => {
        const state = String(legal[key] || '').toLowerCase().replace(/[^a-z0-9_-]/g, '');
        return '<div class="legality-chip ' + state + '"><strong>' +
          escapeHtml(key) + '</strong><span>' +
          escapeHtml(String(legal[key]).replace(/^./, value => value.toUpperCase())) +
          '</span></div>';
      }).join('');
      updated.textContent = card.updated_at ? 'Cached metadata updated: ' + card.updated_at : '';
    } catch (_) {
      if (requestId === requestSequence) {
        subtitle.textContent = 'Could not load cached card metadata.';
      }
    }
  }

  imageZoomTrigger?.addEventListener('click', event => {
    event.preventDefault();
    openEnlargedArtwork();
  });
  closeImageZoomButton?.addEventListener('click', closeEnlargedArtwork);
  imageZoomDialog?.addEventListener('click', event => {
    if (event.target === imageZoomDialog) closeEnlargedArtwork();
  });

  function setMoveStatus(message, isError = false) {
    if (!moveStatus) return;
    moveStatus.textContent = message || '';
    moveStatus.hidden = !message;
    moveStatus.classList.toggle('error', Boolean(isError));
  }

  async function refreshDeckAfterMove() {
    const activeId = activeDeckCardElement?.dataset.cardId;
    if (!activeId) throw new Error('The selected deck card is no longer available.');

    const response = await fetch(window.location.href, {
      credentials: 'same-origin',
      headers: {Accept: 'text/html'}
    });
    if (!response.ok) throw new Error('The deck page could not be refreshed.');
    const markup = await response.text();
    const refreshedDocument = new DOMParser().parseFromString(markup, 'text/html');

    for (const selector of ['.summary-grid', '#deckContextEmpty .deck-context-stats']) {
      const current = document.querySelector(selector);
      const fresh = refreshedDocument.querySelector(selector);
      if (current && fresh) current.replaceWith(document.importNode(fresh, true));
    }

    const selector = '[data-deck-card][data-card-id="' + CSS.escape(String(activeId)) + '"]';
    const currentCard = document.querySelector(selector);
    const refreshedCard = refreshedDocument.querySelector(selector);
    if (!currentCard || !refreshedCard) {
      throw new Error('The allocation succeeded, but the selected card could not be refreshed.');
    }

    const replacement = document.importNode(refreshedCard, true);
    currentCard.replaceWith(replacement);
    activeDeckCardElement = replacement;
    activeSourceFilter = 'current';
    const trigger = replacement.querySelector('[data-card-details-open]');
    if (!trigger) throw new Error('The allocation succeeded, but the card inspector could not be refreshed.');
    trigger.dataset.sourceFilter = activeSourceFilter;
    await openInspector(trigger);
  }

  sourceList?.addEventListener('submit', async event => {
    const form = event.target.closest('.deck-inspector-source-move-form');
    if (!form) return;
    event.preventDefault();
    if (moveInProgress) return;

    const quantityField = form.elements.namedItem('quantity');
    const quantity = quantityField?.value || '1';
    const maximum = Number(quantityField?.max || 0);
    if (!Number.isInteger(Number(quantity)) || Number(quantity) < 1 ||
        (maximum > 0 && Number(quantity) > maximum)) {
      setMoveStatus('Enter a valid quantity of available copies.', true);
      return;
    }

    const confirmation = form.dataset.confirm || 'Move this inventory copy into the deck?';
    if (!window.confirm('Move ' + quantity + ' copy/copies? ' + confirmation)) return;

    const button = form.querySelector('button[type="submit"]');
    const originalLabel = button?.textContent || 'Assign here';
    moveInProgress = true;
    if (button) {
      button.disabled = true;
      button.textContent = 'Moving…';
    }
    setMoveStatus('Updating deck allocation…');

    try {
      const response = await fetch(form.action, {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        headers: {
          Accept: 'application/json',
          'X-Requested-With': 'XMLHttpRequest'
        }
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.success) {
        setMoveStatus(payload.message || payload.error || 'Could not update the deck allocation.', true);
        return;
      }

      try {
        await refreshDeckAfterMove();
        setMoveStatus(payload.message || 'Card allocation updated.');
      } catch (refreshError) {
        setMoveStatus((payload.message || 'Card allocation updated.') +
          ' The allocation succeeded, but the sidebar could not refresh: ' +
          (refreshError.message || 'reload the page to see the latest counts.'), true);
      }
    } catch (_) {
      setMoveStatus('Could not reach the server. The card allocation was not confirmed; check the deck before retrying.', true);
    } finally {
      moveInProgress = false;
      if (button && button.isConnected) {
        button.disabled = false;
        button.textContent = originalLabel;
      }
    }
  });

  sourcePanel?.addEventListener('click', event => {
    const button = event.target.closest('[data-inspector-source-filter]');
    if (!button) return;
    event.preventDefault();
    renderInventorySources(activeSourceRecords, button.dataset.inspectorSourceFilter || 'all', true);
  });
  document.addEventListener('click', event => {
    const trigger = event.target.closest('[data-card-details-open]');
    if (!trigger) return;
    event.preventDefault();
    void openInspector(trigger);
  });
  closeButton.addEventListener('click', closeInspector);
  backdrop.addEventListener('click', closeInspector);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !panel.hidden) closeInspector();
  });
  rulingsSection.addEventListener('toggle', () => {
    if (rulingsSection.open && activeScryfallId) void loadRulings(activeScryfallId);
  });
  rotateLeft.addEventListener('click', () => setRotation(activeRotation - 90));
  rotateRight.addEventListener('click', () => setRotation(activeRotation + 90));
  rotateReset.addEventListener('click', () => setRotation(0));
  window.addEventListener('resize', updateHeaderOffset, {passive: true});
})();