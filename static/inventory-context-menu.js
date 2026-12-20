(() => {
  "use strict";

  const menu = document.getElementById("inventoryCardContextMenu");
  const dialog = document.getElementById("inventoryQuickEditDialog");
  const form = document.getElementById("inventoryQuickEditForm");
  if (!menu || !dialog || !form) return;

  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const updateUrl = menu.dataset.updateUrl || "/update";
  const status = document.getElementById("inventoryQuickEditStatus");
  const submitButton = form.querySelector('button[type="submit"]');
  let activeTile = null;
  let editingTile = null;

  const fields = {
    quantity: document.getElementById("inventoryQuickEditQuantity"),
    rarity: document.getElementById("inventoryQuickEditRarity"),
    finish: document.getElementById("inventoryQuickEditFinish"),
    owner: document.getElementById("inventoryQuickEditOwner"),
    location: document.getElementById("inventoryQuickEditLocation"),
    deck_id: document.getElementById("inventoryQuickEditDeck"),
    for_vending: document.getElementById("inventoryQuickEditVending"),
  };

  function hideMenu() {
    menu.hidden = true;
    activeTile = null;
  }

  function showMenu(tile, x, y) {
    activeTile = tile;
    const vendingAction = menu.querySelector('[data-context-action="vending"]');
    const countsAction = menu.querySelector('[data-context-action="counts"]');
    const assignedToDeck = Boolean(tile.dataset.cardDeckId);
    vendingAction.textContent = tile.dataset.cardVending === "1" ? "Remove from vending" : "Mark for vending";
    vendingAction.disabled = assignedToDeck;
    vendingAction.title = assignedToDeck ? "Unassign this card from its deck first." : "";
    countsAction.hidden = !tile.dataset.scryfallId;

    menu.hidden = false;
    const bounds = menu.getBoundingClientRect();
    const left = Math.max(8, Math.min(x, window.innerWidth - bounds.width - 8));
    const top = Math.max(8, Math.min(y, window.innerHeight - bounds.height - 8));
    menu.style.left = left + "px";
    menu.style.top = top + "px";
    menu.querySelector('button:not([hidden]):not(:disabled)')?.focus({preventScroll: true});
  }

  function openEditor(tile, focusField) {
    if (!tile || tile.dataset.inventoryEditable !== "1") return;
    editingTile = tile;
    hideMenu();
    document.getElementById("inventoryQuickEditCardName").textContent =
      tile.dataset.cardName || "Inventory card";
    fields.quantity.value = tile.dataset.cardQuantity || "1";
    fields.rarity.value = tile.dataset.cardRarity || "";
    fields.finish.value = String(tile.dataset.cardFinish || "normal").trim().toLowerCase();
    fields.owner.value = tile.dataset.cardOwner || "";
    fields.location.value = tile.dataset.cardLocation || "Free";
    fields.deck_id.value = tile.dataset.cardDeckId || "";
    fields.for_vending.checked = tile.dataset.cardVending === "1";
    fields.for_vending.disabled = Boolean(fields.deck_id.value);
    status.textContent = "";
    status.classList.remove("error");
    dialog.showModal();
    (fields[focusField] || fields.quantity).focus();
  }

  document.querySelectorAll('.card-tile[data-inventory-editable="1"]').forEach(tile => {
    tile.addEventListener("contextmenu", event => {
      event.preventDefault();
      showMenu(tile, event.clientX, event.clientY);
    });
  });

  menu.addEventListener("click", async event => {
    const actionButton = event.target.closest("[data-context-action]");
    if (!actionButton || actionButton.disabled || !activeTile) return;
    const tile = activeTile;
    const action = actionButton.dataset.contextAction;

    if (action === "edit") return openEditor(tile);
    if (action === "quantity") return openEditor(tile, "quantity");
    if (action === "rarity") return openEditor(tile, "rarity");

    hideMenu();
    if (action === "counts") {
      tile.querySelector(".counts-button")?.click();
    } else if (action === "move") {
      tile.querySelector(".move-button")?.click();
    } else if (action === "delete") {
      tile.querySelector(".delete-button")?.click();
    } else if (action === "vending") {
      const nextValue = tile.dataset.cardVending !== "1";
      actionButton.disabled = true;
      try {
        const response = await fetch(updateUrl, {
          method: "POST",
          credentials: "same-origin",
          headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken},
          body: JSON.stringify({id: tile.dataset.inventoryItemId, field: "for_vending", value: nextValue})
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.success) {
          window.alert(data.error || "Could not update the vending setting.");
          return;
        }
        tile.dataset.cardVending = nextValue ? "1" : "0";
        window.location.reload();
      } catch (_) {
        window.alert("Could not reach the server. The vending setting was not confirmed.");
      } finally {
        actionButton.disabled = false;
      }
    }
  });

  document.addEventListener("pointerdown", event => {
    if (menu.hidden) return;
    if (!menu.contains(event.target) && !activeTile?.contains(event.target)) hideMenu();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape") hideMenu();
  });
  window.addEventListener("scroll", hideMenu, true);
  window.addEventListener("resize", hideMenu);

  dialog.addEventListener("close", () => { editingTile = null; });
  document.getElementById("inventoryQuickEditClose")?.addEventListener("click", () => dialog.close());
  document.getElementById("inventoryQuickEditCancel")?.addEventListener("click", () => dialog.close());
  fields.deck_id.addEventListener("change", () => {
    fields.for_vending.disabled = Boolean(fields.deck_id.value);
    if (fields.deck_id.value) fields.for_vending.checked = false;
  });

  function changed(field, value) {
    const oldValue = editingTile.dataset[{
      quantity: "cardQuantity",
      rarity: "cardRarity",
      finish: "cardFinish",
      owner: "cardOwner",
      location: "cardLocation",
      deck_id: "cardDeckId",
      for_vending: "cardVending",
    }[field]];
    if (field === "for_vending") return (oldValue === "1") !== value;
    if (field === "deck_id") return (oldValue || "") !== (value || "");
    if (field === "quantity") return String(Number(oldValue || 1)) !== String(value);
    if (field === "rarity") return String(oldValue || "").trim() !== value;
    if (field === "finish") return String(oldValue || "normal").trim().toLowerCase() !== String(value || "normal").trim().toLowerCase();
    return String(oldValue || "") !== String(value || "");
  }

  async function saveField(tile, field, value) {
    const response = await fetch(updateUrl, {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken},
      body: JSON.stringify({id: tile.dataset.inventoryItemId, field, value})
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) {
      throw new Error(data.error || "Could not save " + field + ".");
    }
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (!editingTile) return;

    const quantity = Number(fields.quantity.value);
    if (!Number.isSafeInteger(quantity) || quantity < 1) {
      status.textContent = "Quantity must be a whole number of at least 1.";
      status.classList.add("error");
      fields.quantity.focus();
      return;
    }

    const deckId = fields.deck_id.value || null;
    const values = {
      quantity,
      rarity: fields.rarity.value.trim(),
      finish: fields.finish.value,
      owner: fields.owner.value,
      location: fields.location.value.trim() || "Free",
      deck_id: deckId,
      for_vending: fields.for_vending.checked,
    };
    if (values.deck_id && values.for_vending) {
      status.textContent = "Cards assigned to a deck cannot be marked for vending.";
      status.classList.add("error");
      return;
    }

    const tile = editingTile;
    const changedFields = ["owner", "quantity", "rarity", "finish", "location", "deck_id", "for_vending"]
      .filter(field => changed(field, values[field]));
    if (!changedFields.length) {
      dialog.close();
      return;
    }

    submitButton.disabled = true;
    status.classList.remove("error");
    status.textContent = "Saving changes…";
    let saved = 0;
    try {
      // Set deck membership before vending so the server-side deck/vending rule
      // remains satisfied whether the card is being assigned or unassigned.
      for (const field of changedFields) {
        await saveField(tile, field, values[field]);
        saved += 1;
      }
      status.textContent = "Saved. Refreshing inventory…";
      window.location.reload();
    } catch (error) {
      status.classList.add("error");
      status.textContent = saved
        ? error.message + " " + saved + " other change(s) already saved. Reload to see the current values."
        : error.message;
    } finally {
      submitButton.disabled = false;
    }
  });
})();
