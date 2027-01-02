export async function register() {
  if (process.env.NEXT_RUNTIME === "nodejs") {
    const { checkRuntime } = await import("./lib/deployment-check");
    checkRuntime("server");
  }
}
