"use strict";

const navigation = document.querySelector(".section-nav");
const toggle = navigation.querySelector(".nav-toggle");
const links = [...navigation.querySelectorAll('a[href^="#"]')];
const destinations = links.map((link) => document.getElementById(link.hash.slice(1)));

navigation.classList.add("is-enhanced");
toggle.hidden = false;
toggle.addEventListener("click", () => {
  toggle.setAttribute("aria-expanded", String(toggle.getAttribute("aria-expanded") === "false"));
});

for (const [index, link] of links.entries()) {
  link.addEventListener("click", () => {
    if (getComputedStyle(toggle).display !== "none") {
      toggle.setAttribute("aria-expanded", "false");
      const destination = destinations[index];
      if (destination) {
        destination.setAttribute("tabindex", "-1");
        window.requestAnimationFrame(() => destination.focus({ preventScroll: true }));
      }
    }
  });
}

let pendingUpdate = false;

function updateActiveSection() {
  pendingUpdate = false;
  let current = -1;
  for (let index = 0; index < destinations.length; index += 1) {
    const target = destinations[index];
    if (target && target.getBoundingClientRect().top <= 100) {
      current = index;
    }
  }
  for (let index = 0; index < links.length; index += 1) {
    if (index === current) {
      links[index].setAttribute("aria-current", "location");
    } else {
      links[index].removeAttribute("aria-current");
    }
  }
}

function queueSectionUpdate() {
  if (!pendingUpdate) {
    pendingUpdate = true;
    window.requestAnimationFrame(updateActiveSection);
  }
}

window.addEventListener("scroll", queueSectionUpdate, { passive: true });
window.addEventListener("resize", queueSectionUpdate);
window.addEventListener("hashchange", queueSectionUpdate);
updateActiveSection();

const exampleLanguages = new Map([
  ["bash", "Shell"], ["sh", "Shell"], ["shell", "Shell"], ["console", "Terminal"],
  ["yaml", "YAML"], ["yml", "YAML"], ["json", "JSON"],
]);

async function copyText(code) {
  const text = code.textContent;
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Use the selection fallback when local previews disable clipboard access.
    }
  }
  const selection = window.getSelection();
  if (!selection) return false;
  const prior = Array.from({ length: selection.rangeCount }, (_, index) => selection.getRangeAt(index));
  const range = document.createRange();
  range.selectNodeContents(code);
  selection.removeAllRanges();
  selection.addRange(range);
  try {
    if (document.execCommand("copy")) {
      selection.removeAllRanges();
      prior.forEach((saved) => selection.addRange(saved));
      return true;
    }
  } catch {
    // Leave the code selected for manual copying.
  }
  return false;
}

for (const code of document.querySelectorAll(".guide-body pre > code")) {
  const pre = code.parentElement;
  const example = document.createElement("div");
  example.className = "code-example";
  const toolbar = document.createElement("div");
  toolbar.className = "code-toolbar";
  const label = document.createElement("span");
  const language = [...code.classList].find((name) => name.startsWith("language-"));
  label.textContent = exampleLanguages.get(language?.slice("language-".length)) || "Example";
  const copy = document.createElement("button");
  copy.type = "button";
  copy.textContent = "Copy";
  const status = document.createElement("span");
  status.className = "visually-hidden";
  status.setAttribute("role", "status");
  let timer;
  copy.addEventListener("click", async () => {
    const copied = await copyText(code);
    copy.textContent = copied ? "Copied" : "Selected";
    status.textContent = copied ? "Copied to the clipboard" : "Code selected. Use your copy shortcut.";
    window.clearTimeout(timer);
    timer = window.setTimeout(() => { copy.textContent = "Copy"; }, 1800);
  });
  toolbar.append(label, copy, status);
  pre.before(example);
  example.append(toolbar, pre);
}
