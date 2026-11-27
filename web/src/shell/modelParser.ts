// Pure three.js 3D model parsing and GPU-resource disposal for ModelViewer.
//
// Kept separate from the React/WebGL component so real three.js loaders
// (STLLoader, ThreeMFLoader, OBJLoader, GLTFLoader, FBXLoader) can be unit-
// tested directly against real model bytes without mocking WebGL.

import * as THREE from "three";
import { STLLoader } from "three/examples/jsm/loaders/STLLoader.js";
import { ThreeMFLoader } from "three/examples/jsm/loaders/3MFLoader.js";
import { OBJLoader } from "three/examples/jsm/loaders/OBJLoader.js";
import { GLTFLoader, type GLTFParser } from "three/examples/jsm/loaders/GLTFLoader.js";
import { FBXLoader } from "three/examples/jsm/loaders/FBXLoader.js";
import type { ModelFormat, ModelViewerTheme } from "./codeViewerHelpers";

export interface ParsedModel {
  /** Scene root to mount in the viewer. */
  object: THREE.Object3D;
  /** Default STL material handle so live theme toggles can recolor it. */
  stlMaterial: THREE.MeshStandardMaterial | null;
  /** Idempotent cleanup for all geometries, materials, textures, bitmaps, and owned blob URLs. */
  dispose: () => void;
}

const DATA_URI = /^data:/i;
const BLOCKED_RESOURCE_DATA_URL = "data:,";
const EXTERNAL_RESOURCE_ERROR = "External 3D model resources are not supported.";

interface DisposalSets {
  geometries: Set<THREE.BufferGeometry>;
  materials: Set<THREE.Material>;
  textures: Set<THREE.Texture>;
  skeletons: Set<THREE.Skeleton>;
  bitmaps: Set<{ close: () => void }>;
}

function makeDisposalSets(): DisposalSets {
  return {
    geometries: new Set(),
    materials: new Set(),
    textures: new Set(),
    skeletons: new Set(),
    bitmaps: new Set(),
  };
}

function disposeTexture(texture: THREE.Texture, seen: DisposalSets): void {
  if (seen.textures.has(texture)) return;
  seen.textures.add(texture);
  const image = texture.image as { close?: unknown } | null | undefined;
  if (image && typeof image.close === "function") {
    const closeable = image as { close: () => void };
    if (!seen.bitmaps.has(closeable)) {
      seen.bitmaps.add(closeable);
      closeable.close();
    }
  }
  texture.dispose();
}

function disposeMaterial(material: THREE.Material, seen: DisposalSets): void {
  if (seen.materials.has(material)) return;
  seen.materials.add(material);
  // Texture slots are detected by three.js's `isTexture` flag rather than
  // `instanceof` so loaders and the app never miss a texture across copies.
  for (const value of Object.values(material)) {
    const texture = value as THREE.Texture | null;
    if (texture?.isTexture) disposeTexture(texture, seen);
  }
  material.dispose();
}

/**
 * Dispose all geometries, materials, textures (including `ImageBitmap` sources),
 * and skinned-mesh skeletons reachable from `object`.
 */
export function disposeObject(
  object: THREE.Object3D,
  seen: DisposalSets = makeDisposalSets(),
): void {
  object.traverse((child) => {
    const mesh = child as THREE.Mesh;
    if (mesh.geometry && !seen.geometries.has(mesh.geometry)) {
      seen.geometries.add(mesh.geometry);
      mesh.geometry.dispose();
    }
    const material = mesh.material;
    if (Array.isArray(material)) {
      for (const item of material) disposeMaterial(item, seen);
    } else if (material) {
      disposeMaterial(material, seen);
    }
    if (
      child instanceof THREE.SkinnedMesh &&
      child.skeleton &&
      !seen.skeletons.has(child.skeleton)
    ) {
      seen.skeletons.add(child.skeleton);
      child.skeleton.dispose();
    }
  });
}

function revokeOwnedBlobUrls(urls: Set<string>): void {
  for (const url of urls) URL.revokeObjectURL(url);
  urls.clear();
}

interface GltfResourceEntry {
  uri?: unknown;
}

interface GltfAssetJson {
  buffers?: unknown;
  images?: unknown;
  scenes?: unknown;
}

function assertInlineGltfResources(json: GltfAssetJson): void {
  if (json.buffers !== undefined && !Array.isArray(json.buffers)) {
    throw new Error(EXTERNAL_RESOURCE_ERROR);
  }
  if (json.images !== undefined && !Array.isArray(json.images)) {
    throw new Error(EXTERNAL_RESOURCE_ERROR);
  }
  const buffers = (json.buffers ?? []) as GltfResourceEntry[];
  const images = (json.images ?? []) as GltfResourceEntry[];
  for (const entry of [...buffers, ...images]) {
    if (entry?.uri === undefined) continue;
    if (typeof entry.uri !== "string" || !DATA_URI.test(entry.uri)) {
      throw new Error(EXTERNAL_RESOURCE_ERROR);
    }
  }
}

interface InternalGltfParser extends GLTFParser {
  cache?: { get: (key: string) => unknown };
  sourceCache?: Record<string, Promise<THREE.Texture>>;
}

function cleanupGltfPendingResources(
  parser: InternalGltfParser | null,
  seen: DisposalSets,
  ownedBlobUrls: Set<string>,
): void {
  if (!parser) return;
  const scenes = ((parser.json ?? {}) as GltfAssetJson).scenes;
  const sceneCount = Array.isArray(scenes) ? scenes.length : 0;
  for (let i = 0; i < sceneCount; i++) {
    const pendingScene = parser.cache?.get(`scene:${i}`) as Promise<THREE.Object3D> | undefined;
    if (pendingScene && typeof pendingScene.then === "function") {
      void pendingScene.then(
        (scene) => {
          disposeObject(scene, seen);
        },
        () => {},
      );
    }
  }
  if (!parser.sourceCache) return;
  for (const pending of Object.values(parser.sourceCache)) {
    void pending.then(
      (texture) => {
        if (texture?.isTexture) disposeTexture(texture, seen);
        revokeOwnedBlobUrls(ownedBlobUrls);
      },
      () => {
        revokeOwnedBlobUrls(ownedBlobUrls);
      },
    );
  }
}

const GLB_MAGIC_BYTES = [0x67, 0x6c, 0x54, 0x46] as const; // "glTF"

function isGlbBuffer(buffer: ArrayBuffer): boolean {
  if (buffer.byteLength < 4) return false;
  const header = new Uint8Array(buffer, 0, 4);
  return (
    header[0] === GLB_MAGIC_BYTES[0] &&
    header[1] === GLB_MAGIC_BYTES[1] &&
    header[2] === GLB_MAGIC_BYTES[2] &&
    header[3] === GLB_MAGIC_BYTES[3]
  );
}

function toLocalArrayBuffer(buffer: ArrayBufferLike): ArrayBuffer {
  if (buffer instanceof ArrayBuffer) return buffer;
  const copy = new Uint8Array(buffer.byteLength);
  copy.set(new Uint8Array(buffer));
  return copy.buffer;
}

async function parseGltfModel(buffer: ArrayBuffer): Promise<ParsedModel> {
  const ownedBlobUrls = new Set<string>();
  const seen = makeDisposalSets();
  let blockedExternal = false;
  let activeParser: InternalGltfParser | null = null;

  const manager = new THREE.LoadingManager();
  manager.setURLModifier((url) => {
    if (DATA_URI.test(url)) return url;
    // `assertInlineGltfResources` rejects any user-supplied `blob:` URI in
    // buffers/images before loading starts, so any `blob:` reaching the manager
    // was allocated by GLTFLoader itself from a `bufferView`.
    if (url.toLowerCase().startsWith("blob:")) {
      ownedBlobUrls.add(url);
      return url;
    }
    blockedExternal = true;
    throw new Error(EXTERNAL_RESOURCE_ERROR);
  });

  const loader = new GLTFLoader(manager);
  loader.register((parser) => {
    activeParser = parser as InternalGltfParser;
    return {
      name: "omnigent-inline-resource-guard",
      beforeRoot() {
        assertInlineGltfResources((parser.json ?? {}) as GltfAssetJson);
        return null;
      },
    };
  });

  const gltfInput: ArrayBuffer | string = isGlbBuffer(buffer)
    ? toLocalArrayBuffer(buffer)
    : new TextDecoder().decode(buffer);

  let gltf;
  try {
    gltf = await loader.parseAsync(gltfInput, "");
  } catch (error) {
    cleanupGltfPendingResources(activeParser, seen, ownedBlobUrls);
    revokeOwnedBlobUrls(ownedBlobUrls);
    throw error;
  }

  const allScenes = gltf.scenes?.length ? gltf.scenes : gltf.scene ? [gltf.scene] : [];
  const dispose = () => {
    for (const scene of allScenes) disposeObject(scene, seen);
    cleanupGltfPendingResources(activeParser, seen, ownedBlobUrls);
    revokeOwnedBlobUrls(ownedBlobUrls);
  };

  if (blockedExternal) {
    dispose();
    throw new Error(EXTERNAL_RESOURCE_ERROR);
  }
  if (!gltf.scene) {
    dispose();
    throw new Error("glTF model has no scene.");
  }
  return { object: gltf.scene, stlMaterial: null, dispose };
}

function parseFbxModel(buffer: ArrayBuffer): ParsedModel {
  const ownedBlobUrls = new Set<string>();
  let blockedExternal = false;

  const manager = new THREE.LoadingManager();
  manager.setURLModifier((url) => {
    if (DATA_URI.test(url) || ownedBlobUrls.has(url)) return url;
    blockedExternal = true;
    return BLOCKED_RESOURCE_DATA_URL;
  });

  // FBXLoader.parse is synchronous and allocates blob URLs for embedded binary
  // images before texture resolution. Capture allocations in this synchronous
  // window so unused images and parse failures never leak URLs and foreign
  // `blob:` URIs in untrusted FBX files are never accepted or revoked.
  const originalCreateObjectURL = URL.createObjectURL;
  URL.createObjectURL = ((obj: Blob | MediaSource) => {
    const url = originalCreateObjectURL.call(URL, obj);
    ownedBlobUrls.add(url);
    return url;
  }) as typeof URL.createObjectURL;

  let object: THREE.Group;
  try {
    object = new FBXLoader(manager).parse(buffer, "");
  } catch (error) {
    revokeOwnedBlobUrls(ownedBlobUrls);
    throw error;
  } finally {
    URL.createObjectURL = originalCreateObjectURL;
  }

  const dispose = () => {
    disposeObject(object);
    revokeOwnedBlobUrls(ownedBlobUrls);
  };

  if (blockedExternal) {
    dispose();
    throw new Error(EXTERNAL_RESOURCE_ERROR);
  }
  return { object, stlMaterial: null, dispose };
}

/**
 * Parse raw model bytes into a three.js Object3D for the given format.
 *
 * The `format` comes from the shared `getModelFormat` resolver — the same one
 * that decides dispatch — so the parser only ever sees a format the viewer was
 * routed for. External resource requests are blocked so parsing stays
 * self-contained with no network access.
 *
 * STL carries no material, so we give it a theme-derived surface (`theme`);
 * the returned `stlMaterial` handle lets the caller recolor it on a theme
 * toggle without reparsing.
 */
export async function parseModel(
  format: ModelFormat,
  buffer: ArrayBuffer,
  theme: ModelViewerTheme,
): Promise<ParsedModel> {
  if (format === "stl") {
    const geometry = new STLLoader().parse(buffer);
    const material = new THREE.MeshStandardMaterial({
      color: theme.stlMaterial,
      metalness: 0.1,
      roughness: 0.6,
    });
    const object = new THREE.Mesh(geometry, material);
    return { object, stlMaterial: material, dispose: () => disposeObject(object) };
  }
  if (format === "3mf") {
    const object = new ThreeMFLoader().parse(buffer);
    return { object, stlMaterial: null, dispose: () => disposeObject(object) };
  }
  if (format === "gltf") {
    return parseGltfModel(buffer);
  }
  if (format === "fbx") {
    return parseFbxModel(buffer);
  }
  // OBJ is ASCII text.
  const text = new TextDecoder().decode(buffer);
  const object = new OBJLoader().parse(text);
  return { object, stlMaterial: null, dispose: () => disposeObject(object) };
}
