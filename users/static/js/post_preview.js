// Live preview of a post (feed card and post page) while it is being created or edited.
const MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"];

function parseLocal(value) {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(value || "");
  return m ? { y: +m[1], mo: +m[2], d: +m[3], time: `${m[4]}:${m[5]}` } : null;
}

const formatDay = (t) => `${t.d} ${MONTHS[t.mo - 1]} ${t.y}, ${t.time}`;

// Same rules as includes/event_dates.html
function eventDates(startValue, endValue) {
  const start = parseLocal(startValue);
  if (!start) return "";
  const end = parseLocal(endValue);
  if (!end) return formatDay(start);
  const sameDay = start.y === end.y && start.mo === end.mo && start.d === end.d;
  return sameDay ? `${formatDay(start)}–${end.time}` : `${formatDay(start)} — ${formatDay(end)}`;
}

function truncate(text, limit) {
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

function init() {
  const root = document.querySelector("[data-post-preview]");
  const form = root && root.closest("form");
  if (!form) return;
  const field = (name) => form.elements.namedItem(name);
  const all = (attr) => root.querySelectorAll(`[${attr}]`);
  const urls = [];
  const objectUrl = (file) => {
    const url = URL.createObjectURL(file);
    urls.push(url);
    return url;
  };

  const update = () => {
    urls.splice(0).forEach((u) => URL.revokeObjectURL(u));
    const title = field("title").value.trim() || "Назва посту";
    const type = field("post_type");
    const description = field("description").value.trim();
    const dates = eventDates(field("starts_at").value, field("ends_at").value);
    all("data-preview-title").forEach((el) => { el.textContent = title; });
    all("data-preview-type").forEach((el) => { el.textContent = type.options[type.selectedIndex]?.text || ""; });
    all("data-preview-dates").forEach((el) => { el.textContent = dates; el.hidden = !dates; });
    all("data-preview-excerpt").forEach((el) => { el.textContent = truncate(description, 160); el.hidden = !description; });
    all("data-preview-text").forEach((el) => { el.textContent = description; el.hidden = !description; });

    // Cover: a newly chosen file, else the saved one unless it is marked for removal
    const coverInput = field("cover");
    const removeCover = field("remove_cover");
    let cover = coverInput.files && coverInput.files[0] ? objectUrl(coverInput.files[0]) : null;
    if (!cover && root.dataset.initialCover && !(removeCover && removeCover.checked)) cover = root.dataset.initialCover;
    all("data-preview-cover").forEach((img) => { img.hidden = !cover; if (cover) img.src = cover; });
    all("data-preview-cover-empty").forEach((el) => { el.hidden = Boolean(cover); });

    // Gallery: saved images not marked for removal, then the newly chosen ones
    const gallery = root.querySelector("[data-preview-gallery]");
    const removed = new Set([...form.querySelectorAll('input[name="remove_images"]:checked')].map((c) => c.value));
    gallery.querySelectorAll("[data-existing-image]").forEach((img) => { img.hidden = removed.has(img.dataset.existingImage); });
    gallery.querySelectorAll("[data-new-image]").forEach((img) => img.remove());
    [...(field("images").files || [])].forEach((file) => {
      const img = document.createElement("img");
      img.alt = "";
      img.dataset.newImage = "";
      img.src = objectUrl(file);
      gallery.append(img);
    });
    gallery.hidden = !gallery.querySelector("img:not([hidden])");
  };

  form.addEventListener("input", update);
  form.addEventListener("change", update);
  // certificate_compress.js replaces or removes chosen files without a change event
  form.addEventListener("compress:files", update);
  update();
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
else init();
