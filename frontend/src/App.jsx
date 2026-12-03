// S = 7402
import { useEffect, useState } from "react";
import { api, usePoll } from "./api";
import Fleet from "./pages/Fleet";
import Cart from "./pages/Cart";
import Engineering from "./pages/Engineering";

// Hash routes (#/, #/carts/cart-030, #/engineering): three views do not justify a router dependency.
function useRoute() {
  const [hash, setHash] = useState(window.location.hash.slice(1) || "/");
  useEffect(() => {
    const onChange = () => setHash(window.location.hash.slice(1) || "/");
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return hash;
}

export default function App() {
  const route = useRoute();
  const ready = usePoll(() => api("/ready"), [], 15000);
  const cart = route.match(/^\/carts\/([^/?]+)/);

  return (
    <div className="app">
      <header>
        <strong>Cart Fleet</strong>
        <nav>
          <a href="#/" className={route === "/" ? "active" : ""}>Fleet</a>
          <a href="#/engineering" className={route.startsWith("/engineering") ? "active" : ""}>Engineering</a>
        </nav>
        <span className={`backend ${ready.error ? "down" : "up"}`}>
          {ready.error ? "API unreachable" : ready.loading && !ready.data ? "connecting…" : "API ready"}
        </span>
      </header>
      <main>
        {cart ? <Cart key={cart[1]} cartId={decodeURIComponent(cart[1])}
          initialRange={new URLSearchParams(route.split("?")[1]).get("range")} />
          : route.startsWith("/engineering") ? <Engineering /> : <Fleet />}
      </main>
    </div>
  );
}
