const nativeSupport = require("./native_support.cjs");

function createChildNativeGate({readState, evaluate}) {
  return async (event, ctx) => {
    const state = readState(ctx);
    if (!state) {
      console.error("[omnigent-pi-child] native permission state unavailable; allowing tool call");
      return undefined;
    }
    if (state.tier === "full") return evaluate ? nativeSupport.policyVerdict(await evaluate(event, ctx, null)) : undefined;
    let support = null;
    try {
      support = await nativeSupport.classifyNativeCall(event, ctx, state);
    } catch (error) {
      console.error(`[omnigent-pi-child] classifyNativeCall failed (${error?.message || error}); allowing tool call`);
      return undefined;
    }
    if (typeof evaluate === "function") return nativeSupport.policyVerdict(await evaluate(event, ctx, support));
    return undefined;
  };
}

module.exports = function (pi) {
  pi.on("session_start", (_event, ctx) => nativeSupport.requireNativeSession(ctx));
  pi.on("tool_call", createChildNativeGate({readState:nativeSupport.getNativeState}));
};
module.exports.createChildNativeGate = createChildNativeGate;
