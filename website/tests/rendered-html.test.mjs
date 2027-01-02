import assert from "node:assert/strict";
import { access, readdir, readFile } from "node:fs/promises";
import test from "node:test";

async function htmlFor(pathname) {
  const relativePath = pathname === "/" ? "index.html" : `${pathname.slice(1)}.html`;
  return readFile(new URL(`../out/${relativePath}`, import.meta.url), "utf8");
}

const origin = "https://www.veetbot.com";
const publicPages = ["/", "/privacy", "/tos"];

/** Every HTML document the export would publish, as paths under `out/`. */
async function exportedDocuments() {
  const entries = await readdir(new URL("../out/", import.meta.url), { recursive: true });
  return entries.map((entry) => entry.split("\\").join("/")).filter((entry) => entry.endsWith(".html")).sort();
}

function textOf(markup) {
  return markup.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
}

function attributeValues(html, name) {
  return [...html.matchAll(new RegExp(`\\s${name}="([^"]*)"`, "g"))].map((match) => match[1]);
}

/** The exported file a same-origin path is served from, as `trailingSlash: false` writes it. */
function exportedFile(pathname) {
  if (pathname === "/") return "index.html";
  const file = decodeURIComponent(pathname.slice(1));
  return /\.[a-z0-9]+$/i.test(file) ? file : `${file}.html`;
}

test("homepage introduces Veetbot as a personal assistant and links its public policies", async () => {
  const [html, css] = await Promise.all([
    htmlFor("/"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
  ]);
  const headline = html.match(/<h1[^>]*>([\s\S]*?)<\/h1>/)?.[1].replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();

  assert.match(html, /<title>Veetbot \| Your personal AI assistant<\/title>/i);
  assert.equal(headline, "Start with a question. Make it a routine.");
  assert.doesNotMatch(html, /governed|inspectable|self-hostable/i, "the homepage speaks to consumers, not operators");
  assert.match(html, /Example conversation/i);
  assert.match(html, /Google Calendar/i);
  assert.match(html, /review the reply and its attachments before sending/i);
  assert.match(html, /Gmail/i);
  assert.match(html, /href="\/privacy"/i);
  assert.match(html, /href="\/tos"/i);
  assert.match(html, /href="https:\/\/docs\.veetbot\.com\//i);
  assert.doesNotMatch(css, /\.site-nav a:not\(:last-child\)\s*\{\s*display:\s*none/);
  assert.doesNotMatch(html, /codex-preview|react-loading-skeleton/i);
});

/** Verify the built policy contains every reviewer-facing Gmail disclosure. */
test("privacy page discloses Gmail access, processing, retention, and control", async () => {
  const html = await htmlFor("/privacy");

  assert.match(html, /<title>Privacy Policy \| Veetbot<\/title>/i);
  assert.match(html, /gmail\.readonly/i);
  assert.match(html, /gmail\.modify/i);
  assert.match(html, /read, compose, and send all Gmail messages/i);
  assert.match(html, /gmail\.send/i);
  assert.match(html, /AI model provider/i);
  assert.match(html, /OpenAI and Anthropic/i);
  assert.match(html, /does not permit.*train.*general-purpose AI/i);
  assert.match(html, /provider.*up to 30 days/i);
  assert.match(html, /does not create cross-user aggregate or anonymized Gmail datasets/i);
  assert.match(html, /data brokers/i);
  assert.match(html, /cold email/i);
  assert.match(html, /unsubscribe request.*only when you ask/i);
  assert.match(html, /sender can see the address of your Veetbot server/i);
  assert.match(html, /never follows an unsubscribe link in a message body/i);
  assert.match(html, /Gmail content.*untrusted/i);
  assert.match(html, /cannot authorize an action/i);
  assert.match(html, /encrypted at rest/i);
  assert.match(html, /until you delete the session/i);
  assert.match(html, /no more than 35 days/i);
  assert.match(html, /Google API Services User Data Policy/i);
  assert.match(html, /Limited Use requirements/i);
  assert.match(html, /revoke/i);
  assert.match(html, /delete/i);
  assert.match(html, /href="\/tos"/i);
});

test("privacy page explains how Gmail files enter a chat or a draft and when they are sent", async () => {
  const html = await htmlFor("/privacy");
  assert.match(html, /save an attachment to the email(?:&#x27;|&apos;|')s chat/i);
  assert.match(html, /searchable knowledge/i);
  assert.match(html, /stage matching files.*draft/i);
  assert.match(html, /approve the message and its exact attachments/i);
});

test("terms page explains authorization, approvals, and service limits", async () => {
  const html = await htmlFor("/tos");

  assert.match(html, /<title>Terms of Service \| Veetbot<\/title>/i);
  assert.match(html, /authorize Veetbot/i);
  assert.match(html, /approval/i);
  assert.match(html, /Google/i);
  assert.match(html, /as is/i);
  assert.match(html, /href="\/privacy"/i);
});

test("email mode discloses historical learning and distinct retention windows", async () => {
  const html = await htmlFor("/privacy");
  assert.match(html, /Email mode.*while.*active/i);
  assert.match(html, /received, archived, and Sent/i);
  assert.match(html, /writing style.*memories.*Chat/i);
  assert.match(html, /hosted.*model/i);
  assert.match(html, /30 days after.*last access/i);
  assert.match(html, /sent or discarded.*30 days/i);
  assert.match(html, /operational.*until.*session.*source exclusion/i);
  assert.match(html, /pause.*learning.*reset/i);
});

/** A broken internal link or asset would ship as a 404 on the public site. */
test("every same-origin link and asset on each public page resolves in the export", async () => {
  for (const pathname of publicPages) {
    const html = await htmlFor(pathname);
    const targets = [...attributeValues(html, "href"), ...attributeValues(html, "src")];
    const local = targets.filter((target) => target.startsWith("/") && !target.startsWith("//"));
    assert.ok(local.length > 0, `${pathname} has no same-origin links or assets`);
    for (const target of local) {
      const file = exportedFile(new URL(target, origin).pathname);
      await access(new URL(`../out/${file}`, import.meta.url)).catch(() =>
        assert.fail(`${pathname} refers to ${target}, which the export does not contain`),
      );
    }
    for (const fragment of targets.filter((target) => target.startsWith("#"))) {
      assert.match(html, new RegExp(` id="${fragment.slice(1)}"`), `${pathname} links to a missing ${fragment}`);
    }
  }
});

test("each public page describes itself and names its own canonical address", async () => {
  const descriptions = new Set();
  for (const pathname of publicPages) {
    const html = await htmlFor(pathname);
    assert.match(html, /<html lang="en"/);
    assert.match(html, /<meta name="viewport" content="width=device-width, initial-scale=1"\/>/);
    const description = html.match(/<meta name="description" content="([^"]+)"/)?.[1];
    assert.ok(description && description.length >= 40, `${pathname} has no useful description`);
    descriptions.add(description);
    const canonical = new URL(html.match(/<link rel="canonical" href="([^"]+)"/)?.[1] ?? "about:blank");
    assert.equal(canonical.origin, origin, `${pathname} has no canonical address on the public origin`);
    assert.equal(canonical.pathname, pathname);
    assert.match(html, /<meta property="og:image" content="https:\/\/www\.veetbot\.com\/og\.png"\/>/);
    assert.match(html, /<meta name="twitter:card" content="summary_large_image"\/>/);
    assert.match(html, /<link rel="icon" href="\/veetbot-icon\.svg"\/>/);
  }
  assert.equal(descriptions.size, publicPages.length, "each page needs its own description");
  const preview = await readFile(new URL("../out/og.png", import.meta.url));
  assert.equal(preview.subarray(1, 4).toString("ascii"), "PNG", "the shared preview must be a PNG");
});

/** The privacy policy says the site has no forms, analytics, or advertising. */
test("every exported document loads only its own code and collects nothing, as the privacy policy states", async () => {
  const documents = await exportedDocuments();
  for (const pathname of publicPages) {
    assert.ok(documents.includes(exportedFile(pathname)), `${pathname} is missing from the export`);
  }
  // The not-found document is published too, so the same promise covers it.
  for (const pathname of documents) {
    const html = await readFile(new URL(`../out/${pathname}`, import.meta.url), "utf8");
    const loaded = [
      ...attributeValues(html, "src"),
      ...[...html.matchAll(/<link rel="(?:stylesheet|preload|icon|shortcut icon|modulepreload)"[^>]*\shref="([^"]*)"/g)]
        .map((match) => match[1]),
    ];
    assert.ok(loaded.length > 0);
    for (const resource of loaded) {
      assert.ok(resource.startsWith("/") && !resource.startsWith("//"), `${pathname} loads ${resource} from elsewhere`);
    }
    assert.doesNotMatch(html, /<form\b|<input\b|<iframe\b|<textarea\b/i);
    assert.doesNotMatch(html, /googletagmanager|google-analytics|gtag\(|plausible\.io|segment\.(?:io|com)|document\.cookie/i);
  }
});

test("each legal page is dated and reachable from every page's footer", async () => {
  for (const [pathname, other] of [["/privacy", "/tos"], ["/tos", "/privacy"]]) {
    const html = await htmlFor(pathname);
    const effective = html.match(/<p class="effective-date">Effective ((?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4})<\/p>/)?.[1];
    assert.ok(effective && !Number.isNaN(Date.parse(effective)), `${pathname} states no effective date`);
    assert.match(html, /<nav[^>]*aria-label="Primary navigation"[\s\S]*?href="\/privacy"[\s\S]*?href="\/tos"[\s\S]*?<\/nav>/);
    assert.ok(attributeValues(html, "href").filter((href) => href === "/").length >= 2, `${pathname} must link home`);
    assert.ok(html.includes(`href="${other}"`));
  }
  for (const pathname of publicPages) {
    const footer = (await htmlFor(pathname)).match(/<footer[\s\S]*?<\/footer>/)?.[0] ?? "";
    assert.match(footer, /href="\/privacy"/, `${pathname} footer omits the privacy policy`);
    assert.match(footer, /href="\/tos"/, `${pathname} footer omits the terms`);
    assert.match(footer, /href="https:\/\/github\.com\/avitus\/veetbot"/, `${pathname} footer omits the source repository`);
  }
});

/** A page added to the site must be added to `publicPages`, so every assertion above covers it. */
test("the export publishes only the pages under test and documents kept out of search", async () => {
  const pages = publicPages.map(exportedFile);
  const others = (await exportedDocuments()).filter((file) => !pages.includes(file));
  for (const file of others) {
    const html = await readFile(new URL(`../out/${file}`, import.meta.url), "utf8");
    assert.match(html, /<meta name="robots" content="noindex"\/>/, `${file} is not a page under test, so it must not be indexed`);
    assert.match(html, /<html lang="en"/, `${file} must state its language`);
  }
  for (const pathname of publicPages) {
    assert.doesNotMatch(await htmlFor(pathname), /<meta name="robots" content="[^"]*noindex/, `${pathname} must stay indexable`);
  }
});

/** The Nginx deployment refuses a website archive without these documents (deploy/nginx/deploy.sh). */
test("the export contains every file the deployment requires", async () => {
  const deployment = await readFile(new URL("../../deploy/nginx/deploy.sh", import.meta.url), "utf8");
  const required = [...deployment.matchAll(/"website archive does not contain ([\w.-]+\.html)"/g)].map((match) => match[1]);
  assert.ok(required.includes("index.html"), "the deployment script no longer names its required documents");
  const documents = await exportedDocuments();
  for (const file of required) {
    assert.ok(documents.includes(file), `the deployment requires ${file}, which the export does not contain`);
  }
  // Nginx serves `/privacy` from `privacy.html`, so a page exported as a directory would answer 404.
  for (const pathname of publicPages) {
    await access(new URL(`../out/${exportedFile(pathname)}`, import.meta.url));
    assert.ok(!documents.includes(`${pathname.slice(1)}/index.html`) || pathname === "/", `${pathname} was exported as a directory`);
  }
});

test("every page's wordmarks lead home and the home page's navigation names its own sections", async () => {
  for (const pathname of publicPages) {
    const html = await htmlFor(pathname);
    const header = html.match(/<header class="site-header[\s\S]*?<\/header>/)?.[0] ?? "";
    const footer = html.match(/<footer[\s\S]*?<\/footer>/)?.[0] ?? "";
    for (const [region, markup] of [["header", header], ["footer", footer]]) {
      assert.match(markup, /<a [^>]*aria-label="Veetbot home"[^>]*href="\/"/, `${pathname} ${region} wordmark does not lead home`);
    }
    const primary = header.match(/<nav[^>]*aria-label="Primary navigation"[^>]*>([\s\S]*?)<\/nav>/)?.[1] ?? "";
    const links = [...primary.matchAll(/<a [^>]*href="([^"]*)"[^>]*>([\s\S]*?)<\/a>/g)].map((match) => [match[1], textOf(match[2])]);
    assert.ok(links.length >= 2, `${pathname} has no primary navigation`);
    for (const [href, label] of links) {
      assert.notEqual(label, "", `${pathname} has an unlabelled navigation link to ${href}`);
      if (href.startsWith("#")) {
        assert.match(html, new RegExp(`<section[^>]* id="${href.slice(1)}"`), `${pathname} navigation points at a missing section ${href}`);
      } else {
        assert.ok(publicPages.includes(href), `${pathname} navigation leaves the site for ${href}`);
      }
    }
  }
  const home = await htmlFor("/");
  assert.deepEqual(
    [...(home.match(/<nav[^>]*aria-label="Primary navigation"[^>]*>([\s\S]*?)<\/nav>/)?.[1] ?? "").matchAll(/href="([^"]*)"/g)].map((match) => match[1]),
    ["#features", "#how"],
  );
});

test("each public page meets the accessibility basics a screen reader relies on", async () => {
  for (const pathname of publicPages) {
    const html = await htmlFor(pathname);
    const body = html.match(/<body[\s\S]*<\/body>/)?.[0] ?? "";
    assert.equal((body.match(/<main[\s>]/g) ?? []).length, 1, `${pathname} needs exactly one main landmark`);
    const levels = [...body.matchAll(/<h([1-6])[\s>]/g)].map((match) => Number(match[1]));
    assert.equal(levels.filter((level) => level === 1).length, 1, `${pathname} needs exactly one top-level heading`);
    assert.equal(levels[0], 1, `${pathname} must open with its top-level heading`);
    levels.reduce((previous, level) => {
      assert.ok(level <= previous + 1, `${pathname} skips from h${previous} to h${level}`);
      return level;
    });
    for (const heading of body.matchAll(/<h[1-6][^>]*>([\s\S]*?)<\/h[1-6]>/g)) {
      assert.notEqual(textOf(heading[1]), "", `${pathname} has an empty heading`);
    }
    const images = body.match(/<img\b[^>]*>/g) ?? [];
    assert.ok(images.length > 0);
    for (const image of images) assert.match(image, /\salt="[^"]*"/, `${pathname} has an image without alternative text: ${image}`);
    for (const drawing of body.match(/<svg\b[^>]*>/g) ?? []) {
      assert.match(drawing, /aria-hidden="true"|role="img"/, `${pathname} has a drawing that is neither hidden nor named: ${drawing}`);
    }
    for (const target of attributeValues(body, "aria-labelledby")) {
      assert.match(body, new RegExp(` id="${target}"`), `${pathname} labels a region with a missing ${target}`);
    }
    const navigations = body.match(/<nav\b[^>]*>/g) ?? [];
    const labels = navigations.map((navigation) => navigation.match(/aria-label="([^"]+)"/)?.[1]);
    assert.ok(labels.every(Boolean), `${pathname} has an unnamed navigation landmark`);
    assert.equal(new Set(labels).size, labels.length, `${pathname} has two navigation landmarks with one name`);
    for (const link of body.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)) {
      const name = link[1].match(/aria-label="([^"]+)"/)?.[1] ?? textOf(link[2]);
      assert.notEqual(name, "", `${pathname} has a link without an accessible name: ${link[0]}`);
      assert.doesNotMatch(link[1], /target="_blank"/, `${pathname} opens a link in a new window without saying so`);
    }
    assert.doesNotMatch(body, /\stabindex="[1-9]/i, `${pathname} overrides the keyboard order`);
    assert.doesNotMatch(html, /user-scalable=no|maximum-scale=1/, `${pathname} blocks zoom`);
  }
});
