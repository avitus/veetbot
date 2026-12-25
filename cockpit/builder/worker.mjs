// Internal entry point for the offline builder image. The renderer's VM is
// for loading the bundle, and relies on the container for isolation.
import { buildWidget } from './lib/build.mjs';
import { runCli } from './lib/command.mjs';
import { previewWidget } from './lib/preview.mjs';

await runCli(async ({ files, slug, screen, preview }) => {
  const result = await buildWidget({ files, slug, screen });
  if (!result.ok) return { ok: false, slug, diagnostics: result.diagnostics };
  const report = {
    ok: true, slug, kit_api: result.kit_api, sha256: result.sha256, diagnostics: result.diagnostics,
    bundle: result.bundle, manifest: result.manifest,
  };
  if (preview) {
    const rendered = await previewWidget(result, files, preview);
    if (rendered.diagnostics) return { ok: false, slug, diagnostics: rendered.diagnostics };
    report.preview = rendered.preview;
  }
  return report;
});
