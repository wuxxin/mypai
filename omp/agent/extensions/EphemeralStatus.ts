import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";

export default function ephemeralStatus(pi: ExtensionAPI): void {
    if (process.env.OMP_EPHEMERAL !== "1") {
        return;
    }

    const applyBadge = (ctx: ExtensionContext): void => {
        try {
            if (ctx.ui?.setStatus) {
                const badge = ctx.ui.theme?.fg
                    ? ctx.ui.theme.fg("warning", "priv ⚡ no-hist")
                    : "priv ⚡ no-hist";
                ctx.ui.setStatus("ephemeral", badge);
            }
        } catch {}
    };

    pi.on("session_start", async (_event, ctx) => {
        try {
            if (ctx.sessionManager?.setSessionName) {
                await ctx.sessionManager.setSessionName("ephemeral", "user");
            }
        } catch {}

        applyBadge(ctx);
    });

    pi.on("session_switch", async (_event, ctx) => {
        applyBadge(ctx);
    });
}
