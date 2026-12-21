// Exercise the production page with untrusted DOM events. No hardware events
// are created. Protocol delivery is checked independently in the receiving app.
(() => {
  const connection = document.getElementById("connection");
  if (!connection || !window.PointerEvent) return "unsupported";
  if (connection.dataset.state === "error" || location.hash) return "unpaired";
  if (connection.dataset.state !== "ready") return "waiting";
  const feedback = document.getElementById("feedback");
  if (window.probeSent) {
    if (window.pageError) return window.pageError;
    if (feedback.dataset.error === "true") return "rejected";
    return feedback.textContent === "Stroke delivered." ? "delivered" : "sent";
  }
  const pad = document.getElementById("pad");
  const bounds = pad.getBoundingClientRect();
  if (bounds.width < 150 || bounds.height < 100 || document.documentElement.scrollWidth > innerWidth) {
    return "layout";
  }
  addEventListener("error", event => {
    window.pageError = event.error?.name === "NotFoundError" ? "pointer-not-found" : "page-error";
  });
  const stroke = (type, index, pointerType) => {
    const t = index / 32;
    pad.dispatchEvent(new PointerEvent(type, {
      pointerId: 92, pointerType, isPrimary: true, bubbles: true, cancelable: true,
      clientX: bounds.x + (0.1 + t * 0.8) * bounds.width,
      clientY: bounds.y + (0.5 + 0.3 * Math.sin(2 * Math.PI * t)) * bounds.height,
      pressure: index === 32 ? 0 : 0.1 + 0.85 * t,
      tiltX: -45 + index, tiltY: 20 - index,
      altitudeAngle: 0.65 + 0.7 * t, azimuthAngle: 0.4 + 1.3 * t,
      button: 0, buttons: index === 32 ? 0 : 1
    }));
  };
  stroke("pointerdown", 0, "touch");
  stroke("pointerup", 32, "touch");
  for (let i = 0; i <= 32; i++) {
    stroke(i === 0 ? "pointerdown" : i === 32 ? "pointerup" : "pointermove", i, "pen");
  }
  window.probeSent = true;
  return "sent";
})()
