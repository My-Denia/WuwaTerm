// @ts-check
// The editor and standalone manuscript conversions share one verified kernel.
// The proxy also loads this module as plain ESM. No WASM runs on import.
import {
  CONSISTENCY_LQA_VERSION,
  DOCUMENT_ANCHOR_EXTRACT_VERSION,
  PROOFSHEET_EXPORT_VERSION,
  SEGMENT_LIMIT,
  STRUCTURED_FORMATS_VERSION,
  STRUCTURE_CHECK_VERSION,
  SUBTITLE_QA_VERSION,
  WuwaTermTextKernel,
} from './wasm/index.mjs';

/** Pinned static asset path and manifest metadata for `wuwaterm_text_kernel_wasm.wasm`. */
export const STRUCTURE_KERNEL_WASM_PATH = '/wasm/wuwaterm_text_kernel_wasm.wasm';
export const STRUCTURE_KERNEL_VERSION = '0.4.0';
export const STRUCTURE_KERNEL_SOURCE_COMMIT = 'e5f99c6f46baff9273bd3deb7c7022db53f5c8a8';
export const STRUCTURE_KERNEL_WASM_SHA256 = '7f0ff744724406c7e8de1a7a1ab18591843563c1e0509645a239b2b4e24ef579';

export const TEXT_KERNEL_REQUIRED_CAPABILITIES = /** @type {const} */ ([
  STRUCTURE_CHECK_VERSION,
  'wuwaterm-tm-v1',
  STRUCTURED_FORMATS_VERSION,
  SUBTITLE_QA_VERSION,
  PROOFSHEET_EXPORT_VERSION,
  CONSISTENCY_LQA_VERSION,
  DOCUMENT_ANCHOR_EXTRACT_VERSION,
]);

/** @param {WuwaTermTextKernel} kernel */
function verifyKernelInfo(kernel) {
  const info = kernel.version();
  const caps = Array.isArray(info?.capabilities) ? info.capabilities : [];
  const hasAllCaps = TEXT_KERNEL_REQUIRED_CAPABILITIES.every(cap => caps.includes(cap));
  if (!info || info.version !== STRUCTURE_KERNEL_VERSION || info.segment_limit !== SEGMENT_LIMIT || !hasAllCaps) {
    throw new Error(`Unexpected WASM kernel version: ${JSON.stringify(info)}`);
  }
}

// A live document needs synchronous edits. The workspace waits for the
// verified module once, before accepting the first editor transaction.
/** @type {{ kernel: WuwaTermTextKernel, module: WebAssembly.Module } | undefined} */
export let installedEditor;

/** @param {WebAssembly.Module} module */
export function installEditorModule(module) {
  const kernel = new WuwaTermTextKernel(new WebAssembly.Instance(module));
  verifyKernelInfo(kernel);
  installedEditor = { kernel, module };
  return installedEditor;
}

// Module is structured-cloneable. A dedicated worker receives the compiled
// code once, before any requests, without copying a manuscript or sharing memory.
/** @param {Worker} worker */
export function startKernelWorker(worker) {
  worker.postMessage(currentEditor().module);
}

export function editorKernel() {
  return currentEditor().kernel;
}

// Independent document lifetimes share the verified compiled code. Their
// linear memory and the native handle tables belong to the document.
export function manuscriptKernel() {
  return new WuwaTermTextKernel(new WebAssembly.Instance(currentEditor().module));
}

function currentEditor() {
  if (installedEditor) return installedEditor;
  if (typeof process !== 'undefined' && process.versions?.node && process.getBuiltinModule) {
    const { readFileSync } = process.getBuiltinModule('fs');
    const { createHash } = process.getBuiltinModule('crypto');
    const { fileURLToPath } = process.getBuiltinModule('url');
    const { dirname, join } = process.getBuiltinModule('path');
    // Next standalone changes cwd to its packaged root. Webpack's import.meta.url
    // still points at the build tree, which is absent on the deployment host.
    const root = process.env.NEXT_PUBLIC_WUWATERM_SELFHOST === '1' ? process.cwd() : join(dirname(fileURLToPath(import.meta.url)), '..');
    const path = join(root, 'public', STRUCTURE_KERNEL_WASM_PATH);
    const bytes = readFileSync(path);
    if (createHash('sha256').update(bytes).digest('hex') !== STRUCTURE_KERNEL_WASM_SHA256) {
      throw new Error('WASM SHA-256 mismatch');
    }
    return installEditorModule(new WebAssembly.Module(bytes));
  }
  throw new Error('The manuscript editor has not been loaded');
}

export const STATE_VERSION = 3;
