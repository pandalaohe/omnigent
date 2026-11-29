// Real-parser unit tests for GLB, GLTF, and FBX loading, resource isolation,
// and GPU/ImageBitmap/blob-URL teardown using the installed three.js loaders
// with real model bytes (no loader mocks).

import * as THREE from "three";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { modelViewerTheme } from "./codeViewerHelpers";
import { parseModel } from "./modelParser";

function buildTriangleGltfJson(bufferOverrides: Record<string, unknown> = {}) {
  const positions = new Float32Array([0, 0, 0, 1, 0, 0, 0, 1, 0]);
  const binBytes = new Uint8Array(positions.buffer);
  const json = {
    asset: { version: "2.0" },
    scene: 0,
    scenes: [{ nodes: [0] }],
    nodes: [{ mesh: 0 }],
    meshes: [{ primitives: [{ attributes: { POSITION: 0 } }] }],
    buffers: [{ byteLength: binBytes.byteLength, ...bufferOverrides }],
    bufferViews: [{ buffer: 0, byteOffset: 0, byteLength: binBytes.byteLength }],
    accessors: [
      {
        bufferView: 0,
        componentType: 5126,
        count: 3,
        type: "VEC3",
        min: [0, 0, 0],
        max: [1, 1, 0],
      },
    ],
  };
  return { json, binBytes };
}

function buildMinimalGlb(jsonObj: object, binBytes: Uint8Array): ArrayBuffer {
  const jsonRaw = new TextEncoder().encode(JSON.stringify(jsonObj));
  const jsonPad = (4 - (jsonRaw.byteLength % 4)) % 4;
  const jsonChunkLen = jsonRaw.byteLength + jsonPad;
  const binPad = (4 - (binBytes.byteLength % 4)) % 4;
  const binChunkLen = binBytes.byteLength + binPad;
  const totalLen = 12 + 8 + jsonChunkLen + 8 + binChunkLen;

  const buf = new ArrayBuffer(totalLen);
  const view = new DataView(buf);
  const bytes = new Uint8Array(buf);
  view.setUint32(0, 0x46546c67, true); // "glTF"
  view.setUint32(4, 2, true);
  view.setUint32(8, totalLen, true);
  view.setUint32(12, jsonChunkLen, true);
  view.setUint32(16, 0x4e4f534a, true); // "JSON"
  bytes.set(jsonRaw, 20);
  bytes.fill(0x20, 20 + jsonRaw.byteLength, 20 + jsonChunkLen);
  const binOff = 20 + jsonChunkLen;
  view.setUint32(binOff, binChunkLen, true);
  view.setUint32(binOff + 4, 0x004e4942, true); // "BIN\0"
  bytes.set(binBytes, binOff + 8);
  return buf;
}

function buildMinimalAsciiFbx(extraObjects = "", extraConnections = ""): ArrayBuffer {
  const fbx = `; FBX 7.4.0 project file
FBXHeaderExtension:  {
\tFBXHeaderVersion: 1003
\tFBXVersion: 7400
}
Objects:  {
\tGeometry: 100, "Geometry::Tri", "Mesh" {
\t\tVertices: *9 {
\t\t\ta: 0,0,0,1,0,0,0,1,0
\t\t}
\t\tPolygonVertexIndex: *3 {
\t\t\ta: 0,1,-3
\t\t}
\t\tGeometryVersion: 124
\t}
\tModel: 200, "Model::Tri", "Mesh" {
\t\tVersion: 232
\t\tProperties70:  {
\t\t}
\t}
${extraObjects}}
Connections:  {
\tC: "OO",100,200
\tC: "OO",200,0
${extraConnections}}
`;
  const encoded = new TextEncoder().encode(fbx);
  return encoded.buffer.slice(encoded.byteOffset, encoded.byteOffset + encoded.byteLength);
}

describe("parseModel with real three.js GLTFLoader and FBXLoader", () => {
  const theme = modelViewerTheme("light");
  let originalFetch: typeof globalThis.fetch;

  beforeEach(() => {
    originalFetch = globalThis.fetch;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("parses real binary GLB bytes into a renderable three.js mesh", async () => {
    const { json, binBytes } = buildTriangleGltfJson();
    const glb = buildMinimalGlb(json, binBytes);

    const parsed = await parseModel("gltf", glb, theme);
    const box = new THREE.Box3().setFromObject(parsed.object);
    expect(box.isEmpty()).toBe(false);
    expect(box.max.toArray()).toEqual([1, 1, 0]);
    expect(parsed.stlMaterial).toBeNull();
    parsed.dispose();
  });

  it("parses real UTF-8 embedded .gltf bytes with a data URI buffer", async () => {
    const { json, binBytes } = buildTriangleGltfJson();
    const b64 = Buffer.from(binBytes).toString("base64");
    const embedded = {
      ...json,
      buffers: [
        { byteLength: binBytes.byteLength, uri: `data:application/octet-stream;base64,${b64}` },
      ],
    };
    const encoded = new TextEncoder().encode(JSON.stringify(embedded));
    const buf = encoded.buffer.slice(encoded.byteOffset, encoded.byteOffset + encoded.byteLength);

    // jsdom's fetch does not support data: URLs natively; provide a minimal
    // data-URI decoder so GLTFLoader's real FileLoader decodes the bytes.
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.startsWith("data:")) throw new Error(`unexpected network fetch: ${url}`);
      const payload = Buffer.from(url.slice(url.indexOf(",") + 1), "base64");
      return new Response(payload, { status: 200 });
    }) as typeof fetch;

    const parsed = await parseModel("gltf", buf, theme);
    const box = new THREE.Box3().setFromObject(parsed.object);
    expect(box.isEmpty()).toBe(false);
    expect(box.max.toArray()).toEqual([1, 1, 0]);
    parsed.dispose();
  });

  it("rejects .gltf files referencing external buffers, external images, or foreign blob URIs without fetching", async () => {
    const fetchSpy = vi.fn(() => {
      throw new Error("network fetch must not be called");
    });
    globalThis.fetch = fetchSpy as unknown as typeof fetch;
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    const { json, binBytes } = buildTriangleGltfJson();
    const b64 = Buffer.from(binBytes).toString("base64");
    const inlineBuffers = [
      { byteLength: binBytes.byteLength, uri: `data:application/octet-stream;base64,${b64}` },
    ];

    const hostilePayloads = [
      { ...json, buffers: [{ byteLength: binBytes.byteLength, uri: "scene.bin" }] },
      {
        ...json,
        buffers: [{ byteLength: binBytes.byteLength, uri: "blob:https://host.example/other" }],
      },
      {
        ...json,
        buffers: inlineBuffers,
        images: [{ uri: "https://textures.example/albedo.png" }],
      },
      {
        ...json,
        buffers: inlineBuffers,
        images: [{ uri: "blob:https://host.example/other-preview" }],
      },
      {
        ...json,
        buffers: { "0": { byteLength: binBytes.byteLength, uri: "scene.bin" } },
      },
      {
        ...json,
        buffers: inlineBuffers,
        images: { "0": { uri: "blob:https://host.example/other-preview" } },
      },
    ];

    await Promise.all(
      hostilePayloads.map(async (payload) => {
        const encoded = new TextEncoder().encode(JSON.stringify(payload));
        const buf = encoded.buffer.slice(
          encoded.byteOffset,
          encoded.byteOffset + encoded.byteLength,
        );
        await expect(parseModel("gltf", buf, theme)).rejects.toThrow(/External 3D model resources/);
      }),
    );
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(revokeSpy).not.toHaveBeenCalled();
  });

  it("disposes distinct secondary scenes and closes ImageBitmap sources in multi-scene GLB teardown", async () => {
    const { json, binBytes } = buildTriangleGltfJson();
    const multiSceneJson = {
      ...json,
      scenes: [
        { name: "primary", nodes: [0] },
        { name: "secondary", nodes: [1] },
      ],
      nodes: [{ mesh: 0 }, { mesh: 1 }],
      meshes: [json.meshes[0], { primitives: [{ attributes: { POSITION: 1 } }] }],
      accessors: [...json.accessors, { ...json.accessors[0], name: "secondary" }],
    };
    const glb = buildMinimalGlb(multiSceneJson, binBytes);

    let secondaryGeometryDisposed = false;
    const closeSpy = vi.fn();
    const textureDisposeSpy = vi.fn();
    const fakeTexture = Object.assign(new THREE.Texture(), {
      image: { close: closeSpy },
    });
    vi.spyOn(fakeTexture, "dispose").mockImplementation(textureDisposeSpy);

    const originalAdd = THREE.Group.prototype.add;
    const addSpy = vi.spyOn(THREE.Group.prototype, "add").mockImplementation(function (
      this: THREE.Group,
      ...objects: THREE.Object3D[]
    ) {
      if (this.name === "secondary") {
        for (const obj of objects) {
          if (obj instanceof THREE.Mesh) {
            obj.material = new THREE.MeshStandardMaterial({ map: fakeTexture });
            obj.geometry.addEventListener("dispose", () => {
              secondaryGeometryDisposed = true;
            });
          }
        }
      }
      return originalAdd.apply(this, objects);
    });

    const parsed = await parseModel("gltf", glb, theme);
    addSpy.mockRestore();

    expect(parsed.object.name).toBe("primary");
    expect(secondaryGeometryDisposed).toBe(false);
    parsed.dispose();
    expect(secondaryGeometryDisposed).toBe(true);
    expect(closeSpy).toHaveBeenCalledTimes(1);
    expect(textureDisposeSpy).toHaveBeenCalledTimes(1);
  });

  it("disposes a completed sibling scene when another scene rejects during glTF parse", async () => {
    const { json, binBytes } = buildTriangleGltfJson();
    const brokenSecondScene = {
      ...json,
      scenes: [
        { name: "good", nodes: [0] },
        // References a non-existent node index so scene 1 rejects while scene 0 resolves.
        { name: "broken", nodes: [99] },
      ],
    };
    const glb = buildMinimalGlb(brokenSecondScene, binBytes);

    let goodGeometryDisposed = false;
    let goodMeshCreated = false;
    const originalAdd = THREE.Group.prototype.add;
    const addSpy = vi.spyOn(THREE.Group.prototype, "add").mockImplementation(function (
      this: THREE.Group,
      ...objects: THREE.Object3D[]
    ) {
      if (this.name === "good") {
        for (const obj of objects) {
          if (obj instanceof THREE.Mesh) {
            goodMeshCreated = true;
            obj.geometry.addEventListener("dispose", () => {
              goodGeometryDisposed = true;
            });
          }
        }
      }
      return originalAdd.apply(this, objects);
    });

    try {
      await expect(parseModel("gltf", glb, theme)).rejects.toThrow();
      await vi.waitFor(() => {
        expect(goodMeshCreated).toBe(true);
        expect(goodGeometryDisposed).toBe(true);
      });
    } finally {
      addSpy.mockRestore();
    }
  });

  it("rejects malformed non-array glTF scenes objects without looping on forged length", async () => {
    const forged = new TextEncoder().encode(
      JSON.stringify({ asset: { version: "2.0" }, scenes: { length: 1e9 } }),
    );
    const buf = forged.buffer.slice(forged.byteOffset, forged.byteOffset + forged.byteLength);
    await expect(parseModel("gltf", buf, theme)).rejects.toThrow();
  });

  it("parses real ASCII FBX 7400 bytes into a renderable three.js mesh", async () => {
    const fbxBuf = buildMinimalAsciiFbx();
    const parsed = await parseModel("fbx", fbxBuf, theme);
    const box = new THREE.Box3().setFromObject(parsed.object);
    expect(box.isEmpty()).toBe(false);
    expect(box.max.toArray()).toEqual([1, 1, 0]);
    expect(parsed.stlMaterial).toBeNull();
    parsed.dispose();
  });

  it("rejects FBX files referencing external textures and revokes any URLs allocated during parse", async () => {
    const allocatedUrl = "blob:https://host.example/fbx-allocated-1";
    const createSpy = vi.spyOn(URL, "createObjectURL").mockReturnValue(allocatedUrl);
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    const fbxWithExternalTex = buildMinimalAsciiFbx(
      `\tVideo: 300, "Video::Tex", "Clip" {
\t\tRelativeFilename: "diffuse.png"
\t}
\tTexture: 400, "Texture::Tex", "" {
\t\tFileName: "diffuse.png"
\t}
\tMaterial: 500, "Material::Mat", "" {
\t\tShadingModel: "Phong"
\t}
`,
      `\tC: "OO",300,400
\tC: "OP",400,500,"DiffuseColor"
\tC: "OO",500,200
`,
    );

    await expect(parseModel("fbx", fbxWithExternalTex, theme)).rejects.toThrow(
      /External 3D model resources/,
    );
    expect(createSpy).not.toHaveBeenCalled();

    // When an FBX parse allocates a blob URL before failing (e.g. embedded image
    // followed by a missing external texture), teardown must revoke that URL.
    const originalParse = THREE.TextureLoader.prototype.load;
    const loadSpy = vi.spyOn(THREE.TextureLoader.prototype, "load").mockImplementation(function (
      this: THREE.TextureLoader,
      url: string,
    ) {
      URL.createObjectURL(new Blob([new Uint8Array([1, 2, 3])]));
      return originalParse.call(this, url);
    });

    await expect(parseModel("fbx", fbxWithExternalTex, theme)).rejects.toThrow(
      /External 3D model resources/,
    );
    loadSpy.mockRestore();
    expect(revokeSpy).toHaveBeenCalledWith(allocatedUrl);
  });
});
