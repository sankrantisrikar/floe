import type { ReactNode } from "react";

export const Loading = ({ children }: { children: ReactNode }) => (
  <p className="muted loading" role="status">
    {children}…
  </p>
);

export const Problem = ({ children }: { children: ReactNode }) => (
  <p className="problem" role="alert">
    {children}
  </p>
);
