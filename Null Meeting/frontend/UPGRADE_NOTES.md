# Null Meeting — mobile and reliability upgrade

## Included
- Mobile/tablet meeting layout refinements, safe-area spacing and landscape handling.
- A browser-side Connection Diagnostics panel (secure context, WebSocket/WebRTC API, online state and media-device availability).
- Configurable CORS allowlist using `FRONTEND_ORIGINS`.
- JWT signing key moved to the `SECRET_KEY` environment variable.
- `/health` endpoint for a basic service health check.

## Required Render environment variables
Set these in the backend Render service:
- `SECRET_KEY`: a long, random, private value (at least 32 random bytes is a good operational target).
- `FRONTEND_ORIGINS`: comma-separated exact frontend origins, e.g. `https://your-frontend.vercel.app`.
- Keep your existing database environment variable/configuration unchanged.

If your Render service does not set `RENDER`, the local fallback key is intended only for development. Never deploy with the fallback key.

## Important WebRTC reliability notes
This package does not claim to deliver Zoom/Google Meet-level reliability. The existing project uses peer-to-peer WebRTC signaling and in-memory room state. For dependable calls across restrictive mobile, carrier-grade NAT and corporate networks, configure TURN (for example, a managed TURN provider or coturn) and pass its credentials into the existing `RTCPeerConnection` ICE configuration. For larger rooms, use an SFU media server; a full mesh of peer connections does not scale well.

The diagnostics panel tests browser-side readiness only. It cannot verify remote peer reachability, TURN credentials, server-side room state, or actual media quality.

## Security and production checklist
- Use HTTPS for the frontend and WSS for signaling.
- Set a unique `SECRET_KEY`; rotate it if it was ever exposed. Existing login tokens will become invalid after rotation.
- Set `FRONTEND_ORIGINS` to the exact production frontend origin(s), with no wildcard.
- Add authorization checks to every host-only signaling action on the server before production use. Do not rely on hiding host buttons in the UI.
- Consider moving WebSocket authentication away from URL query parameters; URLs can be captured in access logs.
- Add rate limits to registration/login and validate message sizes/types on WebSocket input.
- Move room membership, waiting-room state and locks to shared storage if deploying multiple backend instances.
- Test camera/microphone permissions, reconnects, screen sharing and TURN on Android Chrome, iOS Safari and desktop browsers.

## Validation
The Python source was syntax-compiled during packaging. Real multi-device WebRTC, TURN traversal and production authorization require deployment tests with at least two independent networks/devices.
