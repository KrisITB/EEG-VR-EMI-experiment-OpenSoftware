// A-Frame shader/component integration for the stimulus runner.

(function registerVrAframe(root) {
    if (typeof AFRAME === 'undefined') return;

    const runnerApi = root.VrStimulusRunner || {};
    const OneShotStimulusRunner = runnerApi.OneShotStimulusRunner;
    const stimulusConfig = root.stimulusConfig || {};
    // vr review V2: work that must wait for rendered frames (the G6 hide ACK).
    if (runnerApi.SceneFrameWaiters && !root.vrSceneFrameWaiters) {
        root.vrSceneFrameWaiters = new runnerApi.SceneFrameWaiters();
    }

    AFRAME.registerShader('tv-static', {
        schema: {
            time: { type: 'time', is: 'uniform' },
        },
        vertexShader: `
            varying vec2 vUv;
            void main() {
                vUv = uv;
                gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
            }
        `,
        fragmentShader: `
            varying vec2 vUv;
            uniform float time;
            float random(vec2 st) {
                return fract(sin(dot(st.xy, vec2(12.9898,78.233))) * 43758.5453123);
            }
            void main() {
                vec2 st = vUv * 800.0;
                float frame = floor(mod(time, 100000.0) * 0.06);
                vec3 colorNoise = vec3(
                    random(st + vec2(frame, 17.0)),
                    random(st + vec2(43.0, frame + 91.0)),
                    random(st + vec2(frame + 151.0, 211.0))
                );
                gl_FragColor = vec4(colorNoise, 1.0);
            }
        `,
    });

    AFRAME.registerComponent('stimulus-timer', {
        init: function () {
            this.runner = new OneShotStimulusRunner(stimulusConfig);
            this.el.stimulusRunner = this.runner;
        },

        tick: function (time) {
            if (root.vrSceneFrameWaiters) root.vrSceneFrameWaiters.tick(time);
            const scene = typeof document !== 'undefined' ? document.querySelector('a-scene') : null;
            const session = (scene && scene.renderer && scene.renderer.xr) ? scene.renderer.xr.getSession() : null;
            if(root.questRefreshEvidenceClient && session) {
                root.questRefreshEvidenceClient.recordCallback(time);
            }

            const currentState = this.runner._currentCondition().visual_state;
            if (currentState === 'NOISE') {
                const targetEl = document.getElementById('surroundSphere') || document.getElementById('noiseSky');
                if (targetEl) {
                    const mesh = targetEl.getObject3D('mesh');
                    if (mesh && mesh.material && mesh.material.uniforms && mesh.material.uniforms.time) {
                        mesh.material.uniforms.time.value = time;
                    }
                }
            }

            this.runner.tick(time, session,
                (newState) => {
                    if (typeof root.applyVisualState === 'function') {
                        root.applyVisualState(newState);
                    }
                },
                (rate, stateLabelText) => {
                    const ws = root.vrWs;
                    if (ws && ws.readyState === WebSocket.OPEN) {
                        ws.send(JSON.stringify({
                            type: 'vr_telemetry',
                            session_id: stimulusConfig.sessionId,
                            activeRate: rate,
                            activeColor: stateLabelText,
                        }));
                    }

                    const stateLabel = document.getElementById('stateLabel');
                    const stateHz = document.getElementById('stateHz');
                    if (stateLabel) stateLabel.textContent = stateLabelText;
                    if (stateHz) stateHz.textContent = `${rate} Hz`;
                },
            );
        },
    });
})(typeof globalThis !== 'undefined' ? globalThis : this);
