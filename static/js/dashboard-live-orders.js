(() => {
  const body = document.body;
  const restaurantId = body.dataset.restaurantId;
  const overviewOrderControls = document.getElementById('overview-order-controls');
  const dock = document.getElementById('order-notification-dock');
  const controls = document.getElementById('order-notification-controls');
  const banner = document.getElementById('order-notification-banner');
  const toggleButton = document.getElementById('order-notification-toggle');
  const muteButton = document.getElementById('order-notification-mute');
  const closeButton = document.getElementById('order-notification-close');
  const pendingCount = document.getElementById('order-notification-count');
  const progress = banner && banner.querySelector('.order-notification-progress');
  const sidebarBadge = document.getElementById('sidebar-pending-badge');

  if (!restaurantId) return;

  const storagePrefix = `menuflow:live-orders:${restaurantId}`;
  const latestIdKey = `${storagePrefix}:latest-id`;
  const latestOrderKey = `${storagePrefix}:latest-order`;
  const dismissedKey = `${storagePrefix}:dismissed`;
  const mutedKey = `${storagePrefix}:muted`;
  const initialLatestId = Number(body.dataset.latestOrderId) || 0;
  const storedLatestId = readSessionValue(latestIdKey);
  let latestId = storedLatestId === null ? initialLatestId : Number(storedLatestId);
  if (!Number.isFinite(latestId) || latestId < 0) latestId = initialLatestId;

  const dismissedIds = readDismissedIds();
  let latestOrder = readLatestOrder();
  let muted = readSessionValue(mutedKey) === 'true';
  let dismissTimer = null;
  let pollInProgress = false;

  updatePendingCount(Number(body.dataset.pendingCount) || 0);

  function readSessionValue(key) {
    try {
      return window.sessionStorage.getItem(key);
    } catch (error) {
      console.warn('Live-order session storage is unavailable.', error);
      return null;
    }
  }

  function writeSessionValue(key, value) {
    try {
      window.sessionStorage.setItem(key, value);
    } catch (error) {
      console.warn('Could not save live-order session state.', error);
    }
  }

  function readDismissedIds() {
    const saved = readSessionValue(dismissedKey);
    if (!saved) return new Set();
    try {
      const values = JSON.parse(saved);
      if (Array.isArray(values)) return new Set(values.map(String));
    } catch (error) {
      console.warn('Could not read dismissed live-order IDs.', error);
    }
    return new Set();
  }

  function saveDismissedIds() {
    writeSessionValue(dismissedKey, JSON.stringify(Array.from(dismissedIds)));
  }

  function normalizeOrder(order) {
    if (!order || !Number.isInteger(Number(order.id))) return null;
    return {
      id: Number(order.id),
      order_code: String(order.order_code || order.id),
      customer_name: String(order.customer_name || 'Customer'),
      order_type: String(order.order_type || ''),
      total_amount: String(order.total_amount || '0.00'),
    };
  }

  function readLatestOrder() {
    const saved = readSessionValue(latestOrderKey);
    if (!saved) return null;
    try {
      return normalizeOrder(JSON.parse(saved));
    } catch (error) {
      console.warn('Could not read the latest live order.', error);
      return null;
    }
  }

  function saveLatestOrder(order) {
    latestOrder = normalizeOrder(order);
    if (latestOrder) {
      writeSessionValue(latestOrderKey, JSON.stringify(latestOrder));
    }
  }

  function updatePendingCount(count) {
    const safeCount = Math.max(0, Number(count) || 0);
    if (pendingCount) {
      pendingCount.textContent = String(safeCount);
      pendingCount.classList.toggle('is-empty', safeCount === 0);
    }

    if (sidebarBadge) {
      sidebarBadge.textContent = String(safeCount);
      sidebarBadge.classList.toggle('hidden', safeCount === 0);
      sidebarBadge.classList.toggle('inline-flex', safeCount > 0);
    }
  }

  function updateMuteButton() {
    muteButton.textContent = muted ? 'Unmute' : 'Mute';
    muteButton.setAttribute('aria-pressed', String(muted));
    muteButton.setAttribute(
      'aria-label',
      muted ? 'Unmute new-order popups' : 'Mute new-order popups',
    );
    muteButton.classList.toggle('is-muted', muted);
  }

  function showBanner(order) {
    const normalized = normalizeOrder(order);
    if (!normalized) return;
    saveLatestOrder(normalized);

    const code = document.getElementById('order-notification-code');
    const customer = document.getElementById('order-notification-customer');
    const total = document.getElementById('order-notification-total');
    if (code) code.textContent = `Order ${normalized.order_code}`;
    if (customer) {
      customer.textContent = [normalized.customer_name, normalized.order_type]
        .filter(Boolean)
        .join(' · ');
    }

    const amount = Number(normalized.total_amount);
    if (total) {
      total.textContent = Number.isFinite(amount)
        ? `PKR ${amount.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
        : 'PKR —';
    }

    banner.dataset.orderId = String(normalized.id);
    banner.hidden = false;
    if (banner.parentElement.classList.contains('order-notification-slot')) {
      banner.parentElement.classList.add('has-order-notification');
    }
    banner.classList.remove('is-entering');
    if (progress) progress.classList.remove('is-running');
    void banner.offsetWidth;
    banner.classList.add('is-entering');
    if (progress) progress.classList.add('is-running');
    toggleButton.setAttribute('aria-expanded', 'true');
    toggleButton.setAttribute('aria-label', 'Hide latest order notification');

    window.clearTimeout(dismissTimer);
    dismissTimer = window.setTimeout(() => hideBanner(true), 30000);
  }

  function hideBanner(markDismissed) {
    if (banner.hidden) return;
    const orderId = banner.dataset.orderId;
    if (markDismissed && orderId) {
      dismissedIds.add(String(orderId));
      saveDismissedIds();
    }
    window.clearTimeout(dismissTimer);
    banner.hidden = true;
    if (banner.parentElement.classList.contains('order-notification-slot')) {
      banner.parentElement.classList.remove('has-order-notification');
    }
    banner.classList.remove('is-entering');
    if (progress) progress.classList.remove('is-running');
    toggleButton.setAttribute('aria-expanded', 'false');
    toggleButton.setAttribute('aria-label', 'Open latest pending order notification');
  }

  function updateOrderCursor(serverLatestId) {
    const parsedId = Number(serverLatestId);
    if (Number.isFinite(parsedId) && parsedId > latestId) {
      latestId = parsedId;
      writeSessionValue(latestIdKey, String(latestId));
    }
  }

  async function pollOrders() {
    if (pollInProgress || document.hidden) return;
    pollInProgress = true;
    try {
      const url = new URL(body.dataset.orderPollUrl, window.location.href);
      url.searchParams.set('since_id', String(latestId));
      const response = await fetch(url.toString(), {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) {
        throw new Error(`Live-order poll returned HTTP ${response.status}`);
      }

      const data = await response.json();
      updatePendingCount(data.pending_count);
      if (data.latest_pending_order) saveLatestOrder(data.latest_pending_order);

      const newOrder = normalizeOrder(data.new_order);
      if (newOrder && newOrder.id > latestId) {
        saveLatestOrder(newOrder);
        if (overviewOrderControls && !muted && !dismissedIds.has(String(newOrder.id))) {
          showBanner(newOrder);
        }
      }
      updateOrderCursor(data.latest_id);
    } catch (error) {
      console.warn('Live-order polling failed.', error);
    } finally {
      pollInProgress = false;
    }
  }

  if (!overviewOrderControls) {
    pollOrders();
    window.setInterval(pollOrders, 12000);
    return;
  }

  const bannerSlot = document.getElementById('dashboard-order-notification-slot');
  const controlsSlot = document.getElementById('dashboard-order-notification-controls-slot');
  const mobileControlsSlot = document.getElementById('mobile-order-notification-controls-slot');
  const placeControlsInMobileHeader = mobileControlsSlot
    && window.matchMedia('(max-width: 1023px)').matches;
  if (bannerSlot) bannerSlot.appendChild(banner);
  if (placeControlsInMobileHeader) {
    mobileControlsSlot.appendChild(controls);
  } else if (controlsSlot) {
    controlsSlot.appendChild(controls);
  }
  if (bannerSlot && (placeControlsInMobileHeader || controlsSlot)) {
    dock.classList.add('is-relocated');
  }

  updateMuteButton();

  toggleButton.addEventListener('click', () => {
    if (!banner.hidden) {
      hideBanner(true);
      return;
    }

    if (latestOrder) {
      showBanner(latestOrder);
      return;
    }

    pollOrders().then(() => {
      if (latestOrder) showBanner(latestOrder);
    });
  });

  closeButton.addEventListener('click', () => hideBanner(true));
  muteButton.addEventListener('click', () => {
    muted = !muted;
    writeSessionValue(mutedKey, String(muted));
    updateMuteButton();
  });

  pollOrders();
  window.setInterval(pollOrders, 12000);
})();
