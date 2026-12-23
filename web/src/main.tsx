import React from "react";
import { createRoot } from "react-dom/client";
import "@fontsource-variable/schibsted-grotesk";
import App from "./App";
import { loadReplay } from "./api";
import "./styles.css";

const root = createRoot(document.getElementById("root")!);
loadReplay()
  .then(() =>
    root.render(
      <React.StrictMode>
        <App />
      </React.StrictMode>,
    ),
  )
  .catch((e) => root.render(<p className="error">Could not load the recorded run: {String(e.message || e)}</p>));
