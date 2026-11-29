import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { FileContentResponse } from "@/hooks/useFileContent";

// ── Mocks ───────────────────────────────────────────────────────────────────
//
// jsdom has no WebGL, so three.js and its loaders are stubbed. The stubs are
// configurable per test via module-level state so we can drive: which loader
// parses (asserting MIME-selected loader), an empty/degenerate result, a parse
// throw, a post-renderer failure, and a rejected blob read. The renderer stub
// records forceContextLoss/dispose so teardown can be asserted.

interface LoaderBehavior {
  // What the active loader's parse should do.
  mode: "valid" | "empty" | "nan" | "throw";
  // If set, the OrbitControls constructor throws AFTER the renderer is created,
  // exercising the partial-init failure/teardown path.
  orbitThrows: boolean;
  // If set, the parsed object carries a mesh whose material references textures
  // (as a textured 3MF/GLB/FBX does), so teardown's texture disposal can be asserted.
  texturedMaterial: boolean;
  // If set, the parsed object includes a SkinnedMesh skeleton so skeleton.dispose
  // can be asserted on teardown.
  skinnedMesh: boolean;
  // Controls GLTF scene shape: default `scene` or missing.
  gltfSceneMode: "scene" | "none";
  // Optional resource URLs to pass through the loader's LoadingManager during parse.
  loaderResourceUrls: string[];
  // Optional deferred gate for async GLTFLoader.parseAsync (to test unmount mid-parse).
  pendingGltf: { promise: Promise<void>; resolve: () => void } | null;
  // Optional simulated FBX embedded binary image allocation during synchronous parse.
  fbxCreateBlobUrl: boolean;
}

const behavior: LoaderBehavior = {
  mode: "valid",
  orbitThrows: false,
  texturedMaterial: false,
  skinnedMesh: false,
  gltfSceneMode: "scene",
  loaderResourceUrls: [],
  pendingGltf: null,
  fbxCreateBlobUrl: false,
};

let skeletonDisposed = false;
let lastResolvedUrls: string[] = [];

// Textures the textured-material mesh references; disposed flags are asserted
// by the teardown test to prove the material's textures are freed, not leaked.
interface TextureRecord {
  isTexture: true;
  disposed: boolean;
  dispose: () => void;
}
function makeTextureRecord(): TextureRecord {
  const rec: TextureRecord = { isTexture: true, disposed: false, dispose: () => {} };
  rec.dispose = () => {
    rec.disposed = true;
  };
  return rec;
}
const materialTextures: { map: TextureRecord; normalMap: TextureRecord } = {
  map: makeTextureRecord(),
  normalMap: makeTextureRecord(),
};

// Records so tests can assert which loader ran and that teardown happened.
const parseCalls: string[] = [];
interface RendererRecord {
  disposed: boolean;
  contextLost: boolean;
  clearColor?: number;
}
let lastRenderer: RendererRecord | null = null;

// The mesh's material, exposed so theme tests can assert its color. Set when
// the STL loader runs (the only format that builds its own material).
let lastMaterial: { color: number } | null = null;

const MockSkinnedMesh = vi.hoisted(
  () =>
    class {
      geometry: unknown;
      material: unknown;
      skeleton: { dispose: () => void };
      constructor(geometry: unknown, material: unknown, skeleton: { dispose: () => void }) {
        this.geometry = geometry;
        this.material = material;
        this.skeleton = skeleton;
      }
    },
);

function makeParsedObject() {
  // A textured mesh mirrors what a 3MF/GLB/FBX loader yields: a material whose
  // slots (map, normalMap) hold Texture instances. disposeObject must free
  // those, so dispose() flips the shared records the teardown test asserts.
  const geometry = behavior.texturedMaterial ? { dispose: () => {} } : null;
  const material = behavior.texturedMaterial
    ? {
        map: materialTextures.map,
        normalMap: materialTextures.normalMap,
        dispose: () => {},
      }
    : null;
  const child = behavior.skinnedMesh
    ? new MockSkinnedMesh(geometry, material, {
        dispose: () => {
          skeletonDisposed = true;
        },
      })
    : { geometry, material };
  // Object3D stand-in. Box3.setFromObject reads boxSpec to decide bounds.
  return {
    boxSpec:
      behavior.mode === "empty"
        ? { empty: true, nan: false }
        : behavior.mode === "nan"
          ? { empty: false, nan: true }
          : { empty: false, nan: false },
    position: { sub: () => {} },
    traverse: (cb: (child: unknown) => void) => cb(child),
  };
}

interface ManagerLike {
  resolveURL: (url: string) => string;
}

function loaderStub(name: string) {
  return class {
    manager?: ManagerLike;
    constructor(manager?: ManagerLike) {
      this.manager = manager;
    }
    parse() {
      parseCalls.push(name);
      if (name === "fbx" && behavior.fbxCreateBlobUrl) {
        const ownedUrl = URL.createObjectURL(new Blob([new Uint8Array([1, 2])]));
        if (this.manager) lastResolvedUrls.push(this.manager.resolveURL(ownedUrl));
      }
      for (const url of behavior.loaderResourceUrls) {
        if (this.manager) lastResolvedUrls.push(this.manager.resolveURL(url));
      }
      if (behavior.mode === "throw") throw new Error("malformed model");
      return makeParsedObject();
    }
  };
}

type GltfPluginCallback = (parser: { json: Record<string, unknown> }) => {
  beforeRoot?: () => unknown;
};

vi.mock("three/examples/jsm/loaders/STLLoader.js", () => ({ STLLoader: loaderStub("stl") }));
vi.mock("three/examples/jsm/loaders/3MFLoader.js", () => ({ ThreeMFLoader: loaderStub("3mf") }));
vi.mock("three/examples/jsm/loaders/OBJLoader.js", () => ({ OBJLoader: loaderStub("obj") }));
vi.mock("three/examples/jsm/loaders/FBXLoader.js", () => ({ FBXLoader: loaderStub("fbx") }));
vi.mock("three/examples/jsm/loaders/GLTFLoader.js", () => ({
  GLTFLoader: class {
    manager?: ManagerLike;
    private pluginCallbacks: GltfPluginCallback[] = [];
    constructor(manager?: ManagerLike) {
      this.manager = manager;
    }
    register(cb: GltfPluginCallback) {
      this.pluginCallbacks.push(cb);
      return this;
    }
    async parseAsync() {
      parseCalls.push("gltf");
      for (const cb of this.pluginCallbacks) {
        cb({ json: {} }).beforeRoot?.();
      }
      if (behavior.pendingGltf) {
        await behavior.pendingGltf.promise;
      }
      for (const url of behavior.loaderResourceUrls) {
        if (this.manager) lastResolvedUrls.push(this.manager.resolveURL(url));
      }
      if (behavior.mode === "throw") throw new Error("malformed gltf");
      const obj = makeParsedObject();
      if (behavior.gltfSceneMode === "none") return { scene: undefined, scenes: [] };
      return { scene: obj, scenes: [obj] };
    }
  },
}));

vi.mock("three/examples/jsm/controls/OrbitControls.js", () => ({
  OrbitControls: class {
    constructor() {
      if (behavior.orbitThrows) throw new Error("orbit init failed");
    }
    enableDamping = false;
    target = { set: () => {} };
    update() {}
    dispose() {}
  },
}));

vi.mock("three", () => {
  class Vector3 {
    x = 0;
    y = 0;
    z = 0;
    set() {
      return this;
    }
    sub() {
      return this;
    }
  }
  class Box3 {
    min = { x: 0, y: 0, z: 0 };
    max = { x: 1, y: 1, z: 1 };
    private empty = false;
    setFromObject(obj: { boxSpec?: { empty: boolean; nan: boolean } }) {
      const box = obj.boxSpec ?? { empty: false, nan: false };
      this.empty = box.empty;
      if (box.nan) this.max = { x: NaN, y: 1, z: 1 };
      return this;
    }
    isEmpty() {
      return this.empty;
    }
    getSize() {
      return { x: 1, y: 1, z: 1 };
    }
    getCenter() {
      return { x: 0, y: 0, z: 0 };
    }
  }
  class PerspectiveCamera {
    fov = 45;
    aspect = 1;
    near = 0.1;
    far = 1000;
    position = new Vector3();
    updateProjectionMatrix() {}
  }
  class WebGLRenderer {
    domElement = document.createElement("canvas");
    // A shared record so tests can assert teardown without aliasing `this`.
    record: RendererRecord = { disposed: false, contextLost: false };
    constructor() {
      lastRenderer = this.record;
    }
    setPixelRatio() {}
    setSize() {}
    setClearColor(color: number) {
      this.record.clearColor = color;
    }
    render() {}
    dispose() {
      this.record.disposed = true;
    }
    forceContextLoss() {
      this.record.contextLost = true;
    }
  }
  class Scene {
    add() {}
    remove() {}
  }
  class LoadingManager {
    private modifier: ((url: string) => string) | null = null;
    setURLModifier(fn: (url: string) => string) {
      this.modifier = fn;
      return this;
    }
    resolveURL(url: string) {
      return this.modifier ? this.modifier(url) : url;
    }
  }
  class Mesh {
    geometry = null;
    material = null;
    position = new Vector3();
    traverse(cb: (c: unknown) => void) {
      cb(this);
    }
  }
  return {
    Vector3,
    Box3,
    PerspectiveCamera,
    WebGLRenderer,
    Scene,
    LoadingManager,
    Mesh,
    SkinnedMesh: MockSkinnedMesh,
    MeshStandardMaterial: class {
      color: { setHex: (hex: number) => void };
      constructor(opts?: { color?: number }) {
        const rec = { hex: opts?.color ?? 0 };
        this.color = {
          setHex: (hex: number) => {
            rec.hex = hex;
            if (lastMaterial) lastMaterial.color = hex;
          },
        };
        lastMaterial = { color: rec.hex };
      }
      dispose() {}
    },
    HemisphereLight: class {
      position = new Vector3();
      intensity: number;
      constructor(_sky?: number, _ground?: number, intensity = 1) {
        this.intensity = intensity;
      }
    },
    DirectionalLight: class {
      position = new Vector3();
      intensity: number;
      constructor(_color?: number, intensity = 1) {
        this.intensity = intensity;
      }
    },
  };
});

// Theme comes from next-themes; drive it per-test via this mutable holder,
// mirroring the mock pattern in MonacoCodeEditor.test.tsx.
const themeState: { resolvedTheme: string } = { resolvedTheme: "light" };
vi.mock("next-themes", () => ({ useTheme: () => themeState }));

import { modelViewerTheme } from "./codeViewerHelpers";
import { ModelViewer } from "./ModelViewer";

// ── Helpers ───────────────────────────────────────────────────────────────────

function makeData(overrides: Partial<FileContentResponse> = {}): FileContentResponse {
  return {
    object: "session.environment.filesystem.file_content",
    path: "part.stl",
    content_type: null,
    encoding: "base64",
    content: "AAAA",
    bytes: 4,
    truncated: false,
    ...overrides,
  };
}

// Deterministic RAF: return an id and DON'T recurse, so the render loop runs
// its body exactly once instead of spinning.
beforeEach(() => {
  behavior.mode = "valid";
  behavior.orbitThrows = false;
  behavior.texturedMaterial = false;
  behavior.skinnedMesh = false;
  behavior.gltfSceneMode = "scene";
  behavior.loaderResourceUrls = [];
  behavior.pendingGltf = null;
  behavior.fbxCreateBlobUrl = false;
  skeletonDisposed = false;
  lastResolvedUrls = [];
  materialTextures.map = makeTextureRecord();
  materialTextures.normalMap = makeTextureRecord();
  parseCalls.length = 0;
  lastRenderer = null;
  lastMaterial = null;
  themeState.resolvedTheme = "light";
  vi.stubGlobal(
    "requestAnimationFrame",
    vi.fn(() => 1),
  );
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("ModelViewer loader selection (unified with dispatch)", () => {
  it("selects the loader by MIME when the extension is unknown", async () => {
    // A file with no recognizable extension but an OBJ content type must parse
    // through the OBJ loader — proving detection and parsing use one resolver.
    render(
      <ModelViewer data={makeData({ path: "blob", content_type: "model/obj" })} path="blob" />,
    );
    await waitFor(() => expect(parseCalls).toContain("obj"));
    expect(parseCalls).not.toContain("stl");
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });

  it("selects the 3MF loader by MIME when the extension is absent", async () => {
    // A file with no recognizable extension but a 3MF content type must parse
    // through the 3MF loader — proving detection and parsing use one resolver.
    render(
      <ModelViewer
        data={makeData({ path: "download", content_type: "model/3mf" })}
        path="download"
      />,
    );
    await waitFor(() => expect(parseCalls).toContain("3mf"));
    expect(parseCalls).not.toContain("stl");
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });

  it("selects the STL loader for a binary .stl (extension fallback)", async () => {
    render(
      <ModelViewer
        data={makeData({ path: "widget.stl", content_type: "application/octet-stream" })}
        path="widget.stl"
      />,
    );
    await waitFor(() => expect(parseCalls).toContain("stl"));
  });

  it("renders directly from a raw preview Blob without calling atob", async () => {
    const atobSpy = vi.spyOn(globalThis, "atob");
    const rawBlob = new Blob([new Uint8Array([1, 2, 3, 4])], { type: "model/stl" });
    render(<ModelViewer blob={rawBlob} contentType="model/stl" path="raw.stl" />);
    await waitFor(() => expect(parseCalls).toContain("stl"));
    expect(atobSpy).not.toHaveBeenCalled();
    expect(screen.queryByText(/Unable to render/)).toBeNull();
    atobSpy.mockRestore();
  });

  it("selects GLTFLoader for .glb, .gltf, and glTF MIME types", async () => {
    const glbBlob = new Blob([new Uint8Array([0x67, 0x6c, 0x54, 0x46])], {
      type: "model/gltf-binary",
    });
    const { unmount } = render(
      <ModelViewer blob={glbBlob} contentType="model/gltf-binary" path="scene.glb" />,
    );
    await waitFor(() => expect(parseCalls).toEqual(["gltf"]));
    expect(screen.queryByText(/Unable to render/)).toBeNull();
    unmount();

    parseCalls.length = 0;
    render(
      <ModelViewer
        data={makeData({ path: "scene.gltf", content_type: "application/json" })}
        path="scene.gltf"
      />,
    );
    await waitFor(() => expect(parseCalls).toEqual(["gltf"]));
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });

  it("selects GLTFLoader by MIME when the extension is absent", async () => {
    render(
      <ModelViewer
        data={makeData({ path: "download", content_type: "model/gltf-binary" })}
        path="download"
      />,
    );
    await waitFor(() => expect(parseCalls).toEqual(["gltf"]));
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });

  it("errors when a glTF asset exposes no scene", async () => {
    behavior.gltfSceneMode = "none";
    render(<ModelViewer data={makeData({ path: "empty.gltf" })} path="empty.gltf" />);
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("selects FBXLoader for .fbx and FBX MIME types", async () => {
    const fbxBlob = new Blob([new Uint8Array([1, 2, 3, 4])], { type: "model/vnd.fbx" });
    const { unmount } = render(
      <ModelViewer blob={fbxBlob} contentType="model/vnd.fbx" path="rig.fbx" />,
    );
    await waitFor(() => expect(parseCalls).toEqual(["fbx"]));
    expect(screen.queryByText(/Unable to render/)).toBeNull();
    unmount();

    parseCalls.length = 0;
    render(
      <ModelViewer
        data={makeData({ path: "download", content_type: "application/vnd.autodesk.fbx" })}
        path="download"
      />,
    );
    await waitFor(() => expect(parseCalls).toEqual(["fbx"]));
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });
});

describe("ModelViewer resource isolation and async cleanup", () => {
  it("tracks FBX-allocated blob URLs, revokes them on unmount, and rejects foreign blob/external URIs", async () => {
    const createSpy = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:fbx-owned-tex");
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    try {
      behavior.fbxCreateBlobUrl = true;
      behavior.loaderResourceUrls = ["data:image/png;base64,AAAA"];
      const { unmount } = render(
        <ModelViewer data={makeData({ path: "character.fbx" })} path="character.fbx" />,
      );
      await waitFor(() => expect(lastRenderer).not.toBeNull());
      expect(lastResolvedUrls).toEqual(["blob:fbx-owned-tex", "data:image/png;base64,AAAA"]);
      expect(revokeSpy).not.toHaveBeenCalled();
      unmount();
      expect(revokeSpy).toHaveBeenCalledWith("blob:fbx-owned-tex");

      // A foreign blob URL not allocated by this FBX parse is rejected and never revoked.
      revokeSpy.mockClear();
      behavior.fbxCreateBlobUrl = false;
      behavior.loaderResourceUrls = ["blob:foreign-preview-url"];
      render(<ModelViewer data={makeData({ path: "hostile.fbx" })} path="hostile.fbx" />);
      expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
      expect(revokeSpy).not.toHaveBeenCalledWith("blob:foreign-preview-url");
    } finally {
      createSpy.mockRestore();
      revokeSpy.mockRestore();
    }
  });

  it("disposes parsed object, skeleton, and owned blob URLs if unmounted while GLTFLoader is pending", async () => {
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    try {
      let resolveParse!: () => void;
      behavior.pendingGltf = {
        promise: new Promise<void>((resolve) => {
          resolveParse = resolve;
        }),
        resolve: () => resolveParse(),
      };
      behavior.texturedMaterial = true;
      behavior.skinnedMesh = true;
      behavior.loaderResourceUrls = ["blob:late-gltf-tex"];

      const { unmount } = render(
        <ModelViewer data={makeData({ path: "slow.glb" })} path="slow.glb" />,
      );
      await waitFor(() => expect(parseCalls).toEqual(["gltf"]));

      // Unmount before parseAsync finishes.
      unmount();
      expect(lastRenderer).toBeNull();

      // Now let parseAsync resolve: resources must be disposed immediately.
      behavior.pendingGltf.resolve();
      await waitFor(() => expect(materialTextures.map.disposed).toBe(true));
      expect(materialTextures.normalMap.disposed).toBe(true);
      expect(skeletonDisposed).toBe(true);
      expect(revokeSpy).toHaveBeenCalledWith("blob:late-gltf-tex");
      expect(lastRenderer).toBeNull();
    } finally {
      revokeSpy.mockRestore();
    }
  });
});

describe("ModelViewer error states", () => {
  it("shows the error overlay for a malformed model (parse throws)", async () => {
    behavior.mode = "throw";
    render(<ModelViewer data={makeData()} path="part.stl" />);
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("shows the error overlay for an empty/degenerate model (blank scene guard)", async () => {
    // OBJLoader can return an empty group for comment-only input; the
    // bounding-box guard must route that to the error UI, not a blank canvas.
    behavior.mode = "empty";
    render(<ModelViewer data={makeData({ path: "empty.obj" })} path="empty.obj" />);
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("shows the error overlay for a model with non-finite bounds", async () => {
    behavior.mode = "nan";
    render(<ModelViewer data={makeData({ path: "nan.obj" })} path="nan.obj" />);
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("shows the truncated message without attempting to parse", async () => {
    render(<ModelViewer data={makeData({ truncated: true })} path="part.stl" />);
    expect(await screen.findByText(/too large to preview/)).toBeDefined();
    expect(parseCalls).toHaveLength(0);
  });
});

describe("ModelViewer error recovery (container stays mounted)", () => {
  it("recovers when props change from invalid to valid", async () => {
    // Start malformed → error overlay shown.
    behavior.mode = "throw";
    const { rerender } = render(<ModelViewer data={makeData()} path="bad.stl" />);
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();

    // A later valid model must render — only possible if the canvas container
    // (and its ref) stayed mounted under the overlay through the error state.
    behavior.mode = "valid";
    rerender(<ModelViewer data={makeData({ path: "good.stl" })} path="good.stl" />);
    await waitFor(() => expect(parseCalls).toContain("stl"));
    await waitFor(() => expect(screen.queryByText(/Unable to render 3D model/)).toBeNull());
    expect(lastRenderer).not.toBeNull();
  });
});

describe("ModelViewer teardown", () => {
  it("releases the renderer/WebGL context on a post-init failure (no leak)", async () => {
    // Renderer is created, then OrbitControls throws — the failure path must
    // tear down the already-created renderer (dispose + forceContextLoss)
    // rather than leaking the context until unmount.
    behavior.orbitThrows = true;
    render(<ModelViewer data={makeData()} path="part.stl" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    await waitFor(() => expect(lastRenderer?.contextLost).toBe(true));
    expect(lastRenderer?.disposed).toBe(true);
    // And the user sees the error UI.
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("releases the renderer/WebGL context on unmount", async () => {
    const { unmount } = render(<ModelViewer data={makeData()} path="part.stl" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(lastRenderer?.contextLost).toBe(false);
    unmount();
    expect(lastRenderer?.contextLost).toBe(true);
    expect(lastRenderer?.disposed).toBe(true);
  });

  it("disposes the material's textures on unmount (no GPU texture leak)", async () => {
    // A textured 3MF's material references textures (map, normalMap). Disposing
    // only the material would leak those GPU allocations, so teardown must free
    // each texture the material holds.
    behavior.texturedMaterial = true;
    const { unmount } = render(
      <ModelViewer data={makeData({ path: "part.3mf" })} path="part.3mf" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(materialTextures.map.disposed).toBe(false);
    unmount();
    expect(materialTextures.map.disposed).toBe(true);
    expect(materialTextures.normalMap.disposed).toBe(true);
  });
});

describe("ModelViewer theme awareness", () => {
  const light = modelViewerTheme("light");
  const dark = modelViewerTheme("dark");

  it("builds the scene from the active light theme", async () => {
    themeState.resolvedTheme = "light";
    render(<ModelViewer data={makeData()} path="part.stl" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    // Canvas clear color and STL material track the light theme.
    expect(lastRenderer?.clearColor).toBe(light.background);
    expect(lastMaterial?.color).toBe(light.stlMaterial);
  });

  it("builds the scene from the active dark theme", async () => {
    themeState.resolvedTheme = "dark";
    render(<ModelViewer data={makeData()} path="part.stl" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(lastRenderer?.clearColor).toBe(dark.background);
    expect(lastMaterial?.color).toBe(dark.stlMaterial);
    // Dark theme brightens the lights so the mesh stays legible.
    expect(dark.background).not.toBe(light.background);
    expect(dark.ambientIntensity).toBeGreaterThan(light.ambientIntensity);
    expect(dark.keyIntensity).toBeGreaterThan(light.keyIntensity);
  });

  it("updates the live scene when the theme toggles (no reload)", async () => {
    themeState.resolvedTheme = "light";
    // Reuse ONE data object across renders: the build effect keys on
    // [data, path], so a fresh object would rebuild and mask the in-place path.
    const stableData = makeData();
    const { rerender } = render(<ModelViewer data={stableData} path="part.stl" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(lastRenderer?.clearColor).toBe(light.background);
    const rendererBefore = lastRenderer;
    const parsesBefore = parseCalls.length;

    // Toggle to dark and re-render with the SAME data/path — the scene must
    // recolor in place rather than rebuild (same renderer, no extra parse).
    themeState.resolvedTheme = "dark";
    rerender(<ModelViewer data={stableData} path="part.stl" />);
    await waitFor(() => expect(lastRenderer?.clearColor).toBe(dark.background));
    expect(lastMaterial?.color).toBe(dark.stlMaterial);
    expect(lastRenderer).toBe(rendererBefore);
    expect(parseCalls.length).toBe(parsesBefore);
  });
});
