declare module "@oh-my-pi/pi-coding-agent" {
  export interface ExtensionContext {
    hasUI?: boolean;
    cwd?: string;
    sessionManager?: {
      getSessionId?: () => string;
      getBranch?: () => unknown[];
      setSessionName?: (name: string, source?: string) => Promise<void> | void;
    };
    ui: {
      notify: (message: string, level?: string) => void;
      confirm?: (title: string, message: string) => Promise<boolean>;
      setStatus?: (key: string, value: string) => void;
      theme?: {
        fg?: (color: string, text: string) => string;
      };
    };
    setInterval?: (fn: () => void, ms: number) => ReturnType<typeof setInterval>;
    resolveToolApproval?: (
      requestId: string,
      decision: { approved: boolean; reason?: string },
    ) => Promise<void> | void;
    [key: string]: unknown;
  }

  export interface ExtensionMessagePayload {
    customType: string;
    content?: string;
    display?: boolean;
    excludeFromContext?: boolean;
    details?: Record<string, unknown>;
    [key: string]: unknown;
  }

  export interface ExtensionAPI {
    on(event: string, handler: (event: any, ctx: ExtensionContext) => unknown): void;
    sendMessage(payload: ExtensionMessagePayload): void;
    registerMessageRenderer(customType: string, renderer: (message: unknown) => unknown): void;
    registerCommand(
      name: string,
      spec: {
        description?: string;
        handler: (args: string, ctx: ExtensionContext) => unknown;
      },
    ): void;
    [key: string]: unknown;
  }
}
