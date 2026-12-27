(function () {
    "use strict";

    // Theme Switching (Dark charcoal default, refined light mode toggle)
    function currentTheme() {
        return document.documentElement.getAttribute("data-theme") || "dark";
    }

    function applyTheme(theme) {
        document.documentElement.setAttribute("data-theme", theme);
        try {
            localStorage.setItem("fp-theme", theme);
        } catch (e) {}

        var icon = document.getElementById("themeIcon");
        var label = document.getElementById("themeLabel");
        if (icon) {
            icon.className = theme === "dark" ? "fa-solid fa-sun" : "fa-solid fa-moon";
        }
        if (label) {
            label.textContent = theme === "dark" ? "Light Mode" : "Dark Mode";
        }
    }

    function toggleTheme() {
        applyTheme(currentTheme() === "dark" ? "light" : "dark");
    }

    document.addEventListener("DOMContentLoaded", function () {
        applyTheme(currentTheme());

        var toggleBtn = document.getElementById("themeToggle");
        var mobileToggleBtn = document.getElementById("mobileThemeToggle");
        if (toggleBtn) toggleBtn.addEventListener("click", toggleTheme);
        if (mobileToggleBtn) mobileToggleBtn.addEventListener("click", toggleTheme);

        // Collapsible Desktop Sidebar
        var appShell = document.getElementById("appShell");
        var collapseBtn = document.getElementById("collapseSidebarBtn");
        if (appShell && collapseBtn) {
            try {
                if (localStorage.getItem("fp-sidebar-collapsed") === "1") {
                    appShell.classList.add("sidebar-collapsed");
                }
            } catch (e) {}

            collapseBtn.addEventListener("click", function () {
                var collapsed = appShell.classList.toggle("sidebar-collapsed");
                collapseBtn.setAttribute("aria-expanded", String(!collapsed));
                try {
                    localStorage.setItem("fp-sidebar-collapsed", collapsed ? "1" : "0");
                } catch (e) {}
            });
        }

        // Mobile Sidebar Drawer
        var sidebar = document.getElementById("sidebar");
        var backdrop = document.getElementById("sidebarBackdrop");
        var openBtn = document.getElementById("openSidebarBtn");
        var closeBtn = document.getElementById("closeSidebarBtn");

        function setSidebar(open) {
            if (!sidebar || !backdrop) return;
            sidebar.classList.toggle("open", open);
            backdrop.classList.toggle("open", open);
        }

        if (openBtn) openBtn.addEventListener("click", function () { setSidebar(true); });
        if (closeBtn) closeBtn.addEventListener("click", function () { setSidebar(false); });
        if (backdrop) backdrop.addEventListener("click", function () { setSidebar(false); });
        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape") setSidebar(false);
        });

        // Live Smart Category Auto-Suggestion + explicit trigger button
        document.querySelectorAll("[data-smart-form]").forEach(function (form) {
            var descInput = form.querySelector("[data-smart-desc]");
            var typeSelect = form.querySelector("[data-smart-type]");
            var catSelect = form.querySelector("[data-smart-cat]");
            var panel = form.closest(".panel") || document;
            var badge = panel.querySelector("#smartSuggestBadge") || document.getElementById("smartSuggestBadge");
            var badgeText = panel.querySelector("#smartSuggestText") || document.getElementById("smartSuggestText");
            var triggerBtn = panel.querySelector("[data-smart-trigger]");
            var timer = null;
            var requestSeq = 0;
            var activeController = null;

            if (!descInput || !typeSelect || !catSelect) return;

            function clearPendingRequest() {
                clearTimeout(timer);
                timer = null;
                requestSeq += 1;
                if (activeController) {
                    try {
                        activeController.abort();
                    } catch (e) {}
                    activeController = null;
                }
                if (triggerBtn) triggerBtn.classList.remove("is-loading");
                return requestSeq;
            }

            function fetchSuggestion(applySelection) {
                var seq = clearPendingRequest();
                var desc = descInput.value.trim();
                if (desc.length < 3) {
                    if (applySelection) {
                        descInput.focus();
                        if (badge && badgeText) {
                            badgeText.textContent = "Enter at least 3 characters first";
                            badge.hidden = false;
                        }
                    } else if (badge) {
                        badge.hidden = true;
                    }
                    return;
                }

                if (triggerBtn) triggerBtn.classList.add("is-loading");
                var controller = typeof AbortController !== "undefined" ? new AbortController() : null;
                activeController = controller;

                var url = "/api/suggest-category?description=" + encodeURIComponent(desc) +
                          "&type=" + encodeURIComponent(typeSelect.value);
                var fetchOpts = controller ? { signal: controller.signal } : undefined;

                fetch(url, fetchOpts)
                    .then(function (r) { return r.ok ? r.json() : null; })
                    .then(function (data) {
                        if (seq !== requestSeq) return;
                        if (!data || !data.category) return;
                        if (badge && badgeText) {
                            badgeText.textContent = "Suggested: " + data.category + " (" + data.reason + ")";
                            badge.hidden = false;
                        }
                        if (applySelection) {
                            var options = Array.prototype.slice.call(catSelect.options || []);
                            var match = options.find(function (opt) { return opt.value === data.category; });
                            catSelect.value = match ? match.value : "Auto";
                        }
                    })
                    .catch(function (err) {
                        if (err && err.name === "AbortError") return;
                    })
                    .finally(function () {
                        if (seq === requestSeq) {
                            activeController = null;
                            if (triggerBtn) triggerBtn.classList.remove("is-loading");
                        }
                    });
            }

            descInput.addEventListener("input", function () {
                clearPendingRequest();
                timer = setTimeout(function () { fetchSuggestion(false); }, 260);
            });
            typeSelect.addEventListener("change", function () { fetchSuggestion(false); });
            if (triggerBtn) {
                triggerBtn.addEventListener("click", function () { fetchSuggestion(true); });
            }
            form.addEventListener("submit", function () {
                clearPendingRequest();
            });
        });

        // Subtle loading indicator on POST forms to prevent duplicate submits
        document.querySelectorAll('form[method="POST"]').forEach(function (form) {
            form.addEventListener("submit", function (e) {
                if (e.defaultPrevented) return;
                var submitter = e.submitter || form.querySelector('button[type="submit"]');
                if (submitter && !submitter.classList.contains("is-loading")) {
                    submitter.classList.add("is-loading");
                }
            });
        });
    });

    function formatMoneyVal(val) {
        var sym = window.APP_CURRENCY_SYMBOL || "₹";
        var loc = window.APP_CURRENCY_CODE === "INR" ? "en-IN" : "en-US";
        return sym + Number(val || 0).toLocaleString(loc, {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2
        });
    }

    // Shared Fintech Chart.js Options Helper
    window.FinPulseCharts = {
        getPalette: function () {
            var styles = getComputedStyle(document.documentElement);
            return {
                text: styles.getPropertyValue("--text-muted").trim() || "#9ca3af",
                textMain: styles.getPropertyValue("--text").trim() || "#f3f4f6",
                grid: styles.getPropertyValue("--grid-line").trim() || "rgba(255,255,255,0.06)",
                surface: styles.getPropertyValue("--surface").trim() || "#13161c",
                surfaceElevated: styles.getPropertyValue("--surface-elevated").trim() || "#181c24",
                border: styles.getPropertyValue("--border-strong").trim() || "rgba(255,255,255,0.16)",
                accent: styles.getPropertyValue("--accent").trim() || "#f59e0b",
                accentSoft: styles.getPropertyValue("--accent-soft").trim() || "rgba(245,158,11,0.14)",
                green: styles.getPropertyValue("--green").trim() || "#34d399",
                greenSoft: "rgba(52, 211, 153, 0.82)",
                red: styles.getPropertyValue("--red").trim() || "#f87171",
                redSoft: "rgba(248, 113, 113, 0.82)"
            };
        },
        seriesColors: function () {
            return ["#f59e0b", "#34d399", "#fbbf24", "#60a5fa", "#a78bfa", "#f87171", "#9ca3af"];
        },
        tooltipConfig: function (palette, isCategory) {
            return {
                backgroundColor: palette.surfaceElevated,
                titleColor: palette.textMain,
                bodyColor: palette.textMain,
                borderColor: palette.border,
                borderWidth: 1,
                padding: 11,
                cornerRadius: 10,
                displayColors: true,
                boxPadding: 5,
                callbacks: {
                    label: function (ctx) {
                        var name = isCategory ? ctx.label : ctx.dataset.label;
                        return " " + name + ": " + formatMoneyVal(ctx.raw);
                    }
                }
            };
        },
        baseOptions: function (palette) {
            return {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: "index", intersect: false },
                plugins: {
                    legend: {
                        labels: {
                            color: palette.text,
                            usePointStyle: true,
                            pointStyle: "circle",
                            boxWidth: 8,
                            padding: 16,
                            font: { family: "Inter, sans-serif", size: 12, weight: "500" }
                        }
                    },
                    tooltip: window.FinPulseCharts.tooltipConfig(palette, false)
                },
                scales: {
                    x: {
                        ticks: {
                            color: palette.text,
                            font: { family: "Inter, sans-serif", size: 11.5 }
                        },
                        grid: { display: false },
                        border: { display: false }
                    },
                    y: {
                        ticks: {
                            color: palette.text,
                            font: { family: "Inter, sans-serif", size: 11.5 },
                            callback: function (v) {
                                var loc = window.APP_CURRENCY_CODE === "INR" ? "en-IN" : "en-US";
                                return (window.APP_CURRENCY_SYMBOL || "₹") + Number(v).toLocaleString(loc);
                            }
                        },
                        grid: {
                            color: palette.grid,
                            borderDash: [4, 4],
                            drawTicks: false
                        },
                        border: { display: false }
                    }
                }
            };
        },
        doughnutOptions: function (palette) {
            return {
                responsive: true,
                maintainAspectRatio: false,
                cutout: "68%",
                plugins: {
                    legend: {
                        position: "bottom",
                        labels: {
                            color: palette.text,
                            usePointStyle: true,
                            pointStyle: "circle",
                            boxWidth: 8,
                            padding: 14,
                            font: { family: "Inter, sans-serif", size: 12, weight: "500" }
                        }
                    },
                    tooltip: window.FinPulseCharts.tooltipConfig(palette, true)
                }
            };
        }
    };
})();
