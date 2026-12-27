/** @odoo-module **/
/**
 * Study materials (portal): shrink photos in the browser before upload, so
 * a 5–10 MB phone photo goes up as a few hundred KB and looks the same on
 * screen and in print (longest side 1920 px — the size Odoo would resize it
 * to on the server anyway — JPEG quality 0.85).
 *
 * Applies to forms marked data-tm-compress-upload. Only JPEG / PNG / WEBP
 * images; PDFs and documents are sent unchanged (Odoo compresses PDFs on
 * the server). If anything goes wrong, or the result isn't smaller, the
 * original file is uploaded.
 */
const MAX_PX = 1920;
const QUALITY = 0.85;
const MIN_BYTES = 300 * 1024;
const IMAGE_TYPES = ["image/jpeg", "image/png", "image/webp"];

async function shrinkImage(file) {
    if (!IMAGE_TYPES.includes(file.type) || !window.createImageBitmap || !window.DataTransfer) {
        return file;
    }
    const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
    const scale = Math.min(1, MAX_PX / Math.max(bitmap.width, bitmap.height));
    if (scale === 1 && file.size < MIN_BYTES) {
        bitmap.close?.();
        return file;
    }
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#fff"; // transparent PNG areas become white, not black
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", QUALITY));
    if (!blob || blob.size >= file.size) {
        return file;
    }
    const name = file.name.replace(/\.(png|webp|jpe?g)$/i, "") + ".jpg";
    return new File([blob], name, { type: "image/jpeg", lastModified: Date.now() });
}

document.addEventListener(
    "submit",
    async (ev) => {
        const form = ev.target;
        if (!(form instanceof HTMLFormElement) || !form.hasAttribute("data-tm-compress-upload")) {
            return;
        }
        if (form.dataset.tmCompressed === "1") {
            return; // second pass: let it submit
        }
        const input = form.querySelector('input[type="file"][name="file"]');
        const file = input?.files?.[0];
        if (!file || !IMAGE_TYPES.includes(file.type)) {
            return;
        }
        ev.preventDefault();
        const button = form.querySelector('button[type="submit"], input[type="submit"]');
        if (button) {
            button.disabled = true;
        }
        try {
            const smaller = await shrinkImage(file);
            if (smaller !== file) {
                const dt = new DataTransfer();
                dt.items.add(smaller);
                input.files = dt.files;
            }
        } catch {
            // keep the original file
        }
        form.dataset.tmCompressed = "1";
        if (button) {
            button.disabled = false;
        }
        form.requestSubmit ? form.requestSubmit(button || undefined) : form.submit();
    },
    true
);
