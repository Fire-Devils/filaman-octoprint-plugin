/*
 * FilaMan plugin for OctoPrint: frontend.
 * All server supplied texts are inserted via text/attr bindings only, never as HTML.
 */
$(function () {
    "use strict";

    var HEX_RE = /^#[0-9a-f]{6}$/i;
    var BLUEPRINT = "filaman";
    var ROW_PAGE = 100;

    function FilamanViewModel(parameters) {
        var self = this;

        self.loginState = parameters[0];
        self.settings = parameters[1];
        self.access = parameters[2];

        var baseUrl = function () {
            return OctoPrint.getBlueprintUrl(BLUEPRINT);
        };

        // ---------------------------------------------------------------- helpers

        self.safeColor = function (c) {
            return typeof c === "string" && HEX_RE.test(c) ? c : null;
        };

        self.swatchStyle = function (colors) {
            var list = [];
            _.each(colors || [], function (c) {
                var ok = self.safeColor(c);
                if (ok) list.push(ok);
            });
            if (!list.length) return {background: "transparent"};
            if (list.length === 1) return {background: list[0]};
            return {background: "linear-gradient(90deg, " + list.join(", ") + ")"};
        };

        self.formatWeight = function (g) {
            if (g === null || g === undefined || !isFinite(g)) return "?";
            return Math.round(g) + " g";
        };

        self.formatLength = function (mm) {
            if (mm === null || mm === undefined || !isFinite(mm)) return "?";
            return (mm / 1000).toFixed(2) + " m";
        };

        self.toolLabel = function (tool) {
            return _.sprintf(gettext("Tool %(tool)d"), {tool: tool});
        };

        self.spoolTitle = function (s) {
            if (!s) return "";
            var parts = [];
            if (s.manufacturer) parts.push(s.manufacturer);
            if (s.name) parts.push(s.name);
            if (!parts.length) parts.push("#" + s.id);
            return parts.join(" ");
        };

        self.spoolSubtitle = function (s) {
            if (!s) return "";
            var parts = [];
            if (s.material) parts.push(s.material);
            if (s.color_name) parts.push(s.color_name);
            return parts.join(" / ");
        };

        self.isLow = function (s) {
            return (
                !!s &&
                s.remaining_g !== null &&
                s.remaining_g !== undefined &&
                s.low_threshold_g > 0 &&
                s.remaining_g <= s.low_threshold_g
            );
        };

        self.canManage = ko.pureComputed(function () {
            var perm = self.access && self.access.permissions
                ? self.access.permissions.PLUGIN_FILAMAN_MANAGE
                : undefined;
            if (!perm) return false;
            return self.loginState.hasPermission(perm);
        });

        self.canRead = function () {
            var perm = self.access && self.access.permissions
                ? self.access.permissions.STATUS
                : undefined;
            return perm ? self.loginState.hasPermission(perm) : true;
        };

        var notify = function (type, text, hide) {
            new PNotify({
                title: "FilaMan",
                text: String(text),
                type: type,
                hide: hide !== false,
                title_escape: true,
                text_escape: true
            });
        };
        self._notify = notify;

        var httpErrorText = function (xhr) {
            var status = xhr ? xhr.status : 0;
            if (status === 404) return gettext("Not found in FilaMan.");
            if (status === 409) return gettext("The data was outdated, it has been refreshed.");
            if (status === 400) return gettext("Invalid request.");
            if (status === 403) return gettext("You do not have permission for this action.");
            if (status === 502) return gettext("FilaMan is not reachable.");
            return gettext("The request failed. See the OctoPrint log for details.");
        };

        // ------------------------------------------------------------------ state

        self.configured = ko.observable(false);
        self.connected = ko.observable(null);
        self.error = ko.observable(null);
        self.trackUsage = ko.observable(true);
        self.tools = ko.observableArray([]);
        self.suggestion = ko.observable(null);
        self.queueEntries = ko.observableArray([]);
        self.queuePending = ko.observable(0);
        self.checkBeforePrint = ko.observable(false);
        self.warnLowMarginG = ko.observable(0);
        self.busy = ko.observable(false);

        self.problemEntries = ko.pureComputed(function () {
            return _.filter(self.queueEntries(), function (e) {
                return e.state === "uncertain" || e.state === "failed";
            });
        });

        self.waitingCount = ko.pureComputed(function () {
            return _.filter(self.queueEntries(), function (e) {
                return e.state === "pending" || e.state === "sending";
            }).length;
        });

        self.connectionText = ko.pureComputed(function () {
            if (!self.configured()) return gettext("Not configured");
            var c = self.connected();
            if (c === true) return gettext("Connected to FilaMan");
            if (c === false) return gettext("FilaMan is not reachable");
            return gettext("Connection not checked yet");
        });

        self.connectionCss = ko.pureComputed(function () {
            var c = self.connected();
            if (!self.configured() || c === null) return "text-muted muted";
            return c ? "text-success" : "text-error";
        });

        self.connectionIcon = ko.pureComputed(function () {
            var c = self.connected();
            if (!self.configured() || c === null) return "fa-question-circle";
            return c ? "fa-check-circle" : "fa-exclamation-triangle";
        });

        self.labels = {
            changeSpool: gettext("Change spool"),
            removeSpool: gettext("Remove spool"),
            noMove: gettext("Do not move spools")
        };

        self.missingSpoolText = function (id) {
            return _.sprintf(gettext("Spool #%(spool)s (details not available)"), {spool: id});
        };

        self.waitingText = ko.pureComputed(function () {
            return _.sprintf(
                gettext("%(count)d usage booking(s) waiting to be sent to FilaMan."),
                {count: self.waitingCount()}
            );
        });

        self.stateText = function (st) {
            switch (st) {
                case "pending":
                    return gettext("waiting to be sent");
                case "sending":
                    return gettext("being sent");
                case "uncertain":
                    return gettext("uncertain");
                case "failed":
                    return gettext("failed");
            }
            return String(st);
        };

        self.entryReason = function (e) {
            var err = e && e.error ? String(e.error) : "";
            if (e && e.state === "uncertain") {
                return gettext("It is unknown whether FilaMan received this usage.");
            }
            if (err === "http_404") return gettext("The spool no longer exists in FilaMan.");
            var m = /^http_(\d+)$/.exec(err);
            if (m) return _.sprintf(gettext("HTTP %(status)s"), {status: m[1]});
            return "";
        };

        self.hasUncertain = ko.pureComputed(function () {
            return _.some(self.queueEntries(), function (e) {
                return e.state === "uncertain";
            });
        });

        self.errorText = ko.pureComputed(function () {
            switch (self.error()) {
                case null:
                case "":
                    return "";
                case "not_reachable":
                    return gettext("FilaMan is not reachable. Check the address and the network.");
                case "tls":
                    return gettext("TLS/certificate error. Check the certificate or disable certificate verification.");
                case "auth":
                    return gettext("The API key was rejected or lacks permissions.");
                case "not_filaman":
                    return gettext("The address does not answer like a FilaMan server.");
                case "invalid_url":
                    return gettext("The FilaMan address is invalid.");
            }
            return gettext("The connection to FilaMan failed. See the OctoPrint log for details.");
        });

        self.entryText = function (e) {
            return _.sprintf(
                gettext("Tool %(tool)d, spool #%(spool)s, %(length)s of filament"),
                {
                    tool: e.tool,
                    spool: e.spool_id,
                    length: self.formatLength(e.length_mm)
                }
            );
        };

        self.suggestionText = ko.pureComputed(function () {
            var s = self.suggestion();
            if (!s) return "";
            return _.sprintf(
                gettext("The scale weighed %(spool)s. Assign it to %(tool)s?"),
                {spool: self.spoolTitle(s.spool) + " (#" + s.spool.id + ")", tool: self.toolLabel(s.tool)}
            );
        });

        self.fromState = function (data) {
            if (!data) return;
            self.configured(!!data.configured);
            self.connected(data.connected === undefined ? null : data.connected);
            self.error(data.error || null);
            self.trackUsage(data.track_usage !== false);
            self.checkBeforePrint(!!data.check_before_print);
            self.warnLowMarginG(Number(data.warn_low_margin_g) || 0);
            self.tools(
                _.map(data.tools || [], function (t) {
                    return {
                        tool: t.tool,
                        spool: t.spool || null,
                        spool_id: t.spool_id === undefined ? null : t.spool_id,
                        used_mm: t.used_mm || 0
                    };
                })
            );
            self.suggestion(data.suggestion && data.suggestion.spool ? data.suggestion : null);
            var q = data.queue || {};
            self.queuePending(q.pending || 0);
            self.queueEntries(q.entries || []);
        };

        self.requestState = function () {
            if (!self.canRead()) return $.Deferred().resolve().promise();
            return OctoPrint.get(baseUrl() + "state")
                .done(self.fromState)
                .fail(function () {
                    self.connected(null);
                });
        };

        var stateTimer = null;
        var scheduleStateReload = function () {
            if (stateTimer) clearTimeout(stateTimer);
            stateTimer = setTimeout(function () {
                stateTimer = null;
                self.requestState();
            }, 150);
        };

        var post = function (path, data) {
            self.busy(true);
            return OctoPrint.postJson(baseUrl() + path, data || {})
                .done(function (resp) {
                    if (resp && resp.tools !== undefined) self.fromState(resp);
                    else self.requestState();
                })
                .fail(function (xhr) {
                    notify("error", httpErrorText(xhr));
                    self.requestState();
                })
                .always(function () {
                    self.busy(false);
                });
        };

        // ---------------------------------------------------------------- actions

        self.removeSpool = function (toolEntry) {
            if (!self.canManage()) return;
            post("tools/" + toolEntry.tool + "/spool", {spool_id: null});
        };

        self.acceptSuggestion = function () {
            var s = self.suggestion();
            if (!s || !self.canManage()) return;
            post("suggestion/accept", {id: s.id});
        };

        self.dismissSuggestion = function () {
            var s = self.suggestion();
            if (!s || !self.canManage()) return;
            post("suggestion/dismiss", {id: s.id});
        };

        self.retryEntry = function (entry) {
            if (!self.canManage()) return;
            var go = function () {
                post("queue/" + encodeURIComponent(entry.id) + "/retry");
            };
            if (entry.state === "uncertain") {
                var body = $("<div></div>");
                body.append(
                    $("<p></p>").text(
                        gettext(
                            "It is unknown whether this usage was already booked in FilaMan. Sending it again may book it twice."
                        )
                    )
                );
                body.append($("<p></p>").text(self.entryText(entry)));
                showConfirmationDialog({
                    title: gettext("Send again?"),
                    html: body,
                    proceed: gettext("Send again"),
                    onproceed: go
                });
            } else {
                go();
            }
        };

        self.discardEntry = function (entry) {
            if (!self.canManage()) return;
            var body = $("<div></div>");
            body.append(
                $("<p></p>").text(
                    gettext("The usage will be lost and will not be booked in FilaMan.")
                )
            );
            body.append($("<p></p>").text(self.entryText(entry)));
            showConfirmationDialog({
                title: gettext("Discard usage?"),
                html: body,
                proceed: gettext("Discard"),
                onproceed: function () {
                    post("queue/" + encodeURIComponent(entry.id) + "/discard");
                }
            });
        };

        // ------------------------------------------------------------ spool modal

        var MODAL = "#plugin_filaman_spool_modal";

        self.modalTool = ko.observable(0);
        self.modalTitle = ko.pureComputed(function () {
            return _.sprintf(gettext("Select spool for %(tool)s"), {
                tool: self.toolLabel(self.modalTool())
            });
        });
        self.spools = ko.observableArray([]);
        self.spoolsLoading = ko.observable(false);
        self.spoolsError = ko.observable(false);
        self.search = ko.observable("");
        self.sortKey = ko.observable("manufacturer");
        self.sortAsc = ko.observable(true);
        self.rowLimit = ko.observable(ROW_PAGE);
        var locationNames = ko.observable({});

        self.searchRated = ko.pureComputed(self.search).extend({
            rateLimit: {timeout: 150, method: "notifyWhenChangesStop"}
        });

        self.search.subscribe(function () {
            self.rowLimit(ROW_PAGE);
        });

        self.locationName = function (id) {
            if (id === null || id === undefined) return "";
            var n = locationNames()[id];
            return n === undefined ? "#" + id : n;
        };

        var prepareSpool = function (s) {
            var loc = s.location_id;
            var hay = [
                s.id,
                s.name,
                s.manufacturer,
                s.material,
                s.subgroup,
                s.color_name,
                s.lot_number,
                s.diameter_mm
            ];
            return {
                spool: s,
                hay: function () {
                    return (
                        hay.join(" ") + " " + self.locationName(loc)
                    ).toLowerCase();
                }
            };
        };

        var prepared = ko.observableArray([]).extend({deferred: true});

        var sortValue = function (p, key) {
            var s = p.spool;
            switch (key) {
                case "id":
                    return s.id;
                case "manufacturer":
                    return (s.manufacturer || "").toLowerCase() + "\u0000" + (s.name || "").toLowerCase();
                case "material":
                    return (s.material || "").toLowerCase() + "\u0000" + (s.subgroup || "").toLowerCase();
                case "color":
                    return (s.color_name || "").toLowerCase();
                case "remaining":
                    return s.remaining_g === null || s.remaining_g === undefined ? null : s.remaining_g;
                case "location":
                    return self.locationName(s.location_id).toLowerCase();
                case "lot":
                    return (s.lot_number || "").toLowerCase();
            }
            return 0;
        };

        self.filteredSpools = ko.pureComputed(function () {
            var terms = _.filter(self.searchRated().toLowerCase().split(/\s+/), function (t) {
                return t.length > 0;
            });
            var names = locationNames(); // dependency for the location search
            var list = prepared();
            if (terms.length) {
                list = _.filter(list, function (p) {
                    var h = p.hay();
                    for (var i = 0; i < terms.length; i++) {
                        if (h.indexOf(terms[i]) === -1) return false;
                    }
                    return true;
                });
            } else {
                list = list.slice(0);
            }
            var key = self.sortKey();
            var dir = self.sortAsc() ? 1 : -1;
            var cache = new Map();
            _.each(list, function (p) {
                cache.set(p, sortValue(p, key));
            });
            list.sort(function (a, b) {
                var va = cache.get(a);
                var vb = cache.get(b);
                if (va === null && vb === null) return a.spool.id - b.spool.id;
                if (va === null) return 1; // unknown always last
                if (vb === null) return -1;
                if (va < vb) return -dir;
                if (va > vb) return dir;
                return a.spool.id - b.spool.id;
            });
            return list;
        });

        self.visibleSpools = ko.pureComputed(function () {
            return _.map(self.filteredSpools().slice(0, self.rowLimit()), function (p) {
                return p.spool;
            });
        });

        self.hiddenCount = ko.pureComputed(function () {
            return Math.max(0, self.filteredSpools().length - self.rowLimit());
        });

        self.showMore = function () {
            self.rowLimit(self.rowLimit() + ROW_PAGE);
        };

        self.sortBy = function (key) {
            if (self.sortKey() === key) {
                self.sortAsc(!self.sortAsc());
            } else {
                self.sortKey(key);
                self.sortAsc(true);
            }
        };

        self.sortIcon = function (key) {
            if (self.sortKey() !== key) return "fa-sort muted";
            return self.sortAsc() ? "fa-sort-up" : "fa-sort-down";
        };

        self.sortAria = function (key) {
            if (self.sortKey() !== key) return "none";
            return self.sortAsc() ? "ascending" : "descending";
        };

        self.loadLocations = function () {
            return OctoPrint.get(baseUrl() + "locations").done(function (resp) {
                var map = {};
                _.each((resp && resp.locations) || [], function (l) {
                    map[l.id] = l.name;
                });
                locationNames(map);
                self.locations(resp.locations || []);
            });
        };

        self.loadSpools = function (refresh) {
            self.spoolsLoading(true);
            self.spoolsError(false);
            var url = baseUrl() + "spools" + (refresh ? "?refresh=1" : "");
            return OctoPrint.get(url)
                .done(function (resp) {
                    var list = (resp && resp.spools) || [];
                    self.spools(list);
                    prepared(_.map(list, prepareSpool));
                })
                .fail(function () {
                    self.spoolsError(true);
                })
                .always(function () {
                    self.spoolsLoading(false);
                });
        };

        self.refreshSpools = function () {
            self.loadLocations();
            self.loadSpools(true);
        };

        self.openSpoolModal = function (toolEntry) {
            if (!self.canManage()) return;
            self.modalTool(toolEntry.tool);
            self.search("");
            self.rowLimit(ROW_PAGE);
            self.loadLocations();
            self.loadSpools(false);
            $(MODAL).modal("show");
            setTimeout(function () {
                $(MODAL).find("input.filaman-search").trigger("focus");
            }, 300);
        };

        self.chooseSpool = function (spool) {
            if (!self.canManage()) return;
            $(MODAL).modal("hide");
            post("tools/" + self.modalTool() + "/spool", {spool_id: spool.id});
        };

        self.currentSpoolId = function () {
            var t = _.find(self.tools(), function (x) {
                return x.tool === self.modalTool();
            });
            return t ? t.spool_id : null;
        };

        // ---------------------------------------------------------------- settings

        self.locations = ko.observableArray([]);
        self.apiKeyInput = ko.observable("");
        self.testing = ko.observable(false);
        self.testResult = ko.observable(null);
        self.testOk = ko.observable(false);
        self.locLoading = ko.observable(false);
        self.locStatus = ko.observable(null);
        self.locStatusOk = ko.observable(false);
        self.newLocationName = ko.observable("");
        self.toolsStatus = ko.observable(null);
        self.toolsLoading = ko.observable(false);

        var plug = function () {
            return self.settings.settings.plugins.filaman;
        };

        self.locationOptions = ko.pureComputed(function () {
            var s = plug();
            var stored = s ? s.location_id() : null;
            var list = [{id: null, name: gettext("Do not move spools")}];
            var found = false;
            _.each(self.locations(), function (l) {
                if (l.id === stored) found = true;
                list.push({id: l.id, name: l.name});
            });
            if (stored !== null && stored !== undefined && !found) {
                list.push({id: stored, name: "#" + stored});
            }
            return list;
        });

        self.locationProxy = ko.pureComputed({
            read: function () {
                var s = plug();
                if (!s) return null;
                var v = s.location_id();
                return v === undefined ? null : v;
            },
            write: function (v) {
                if (v === undefined) return; // not in the option list: never change the stored value
                plug().location_id(v === null || v === "" ? null : Number(v));
            }
        });

        self.autosetToolOptions = ko.pureComputed(function () {
            var s = plug();
            var stored = s ? parseInt(s.autoset_tool(), 10) : 0;
            var n = Math.max(1, self.tools().length);
            var list = _.range(n);
            if (isFinite(stored) && stored >= 0 && list.indexOf(stored) === -1) {
                list.push(stored);
            }
            return list;
        });

        self.testResultText = function (code) {
            switch (code) {
                case "ok":
                    return gettext("Connection successful.");
                case "not_reachable":
                    return gettext("FilaMan is not reachable. Check the address and the network.");
                case "tls":
                    return gettext(
                        "TLS/certificate error. Check the certificate or disable certificate verification."
                    );
                case "auth":
                    return gettext("The API key was rejected or lacks permissions.");
                case "not_filaman":
                    return gettext("The address does not answer like a FilaMan server.");
            }
            return gettext("The connection test failed.");
        };

        var locErrorText = function (xhr) {
            if (xhr && xhr.status === 403) {
                return gettext("You do not have permission for this action.");
            }
            var code = xhr && xhr.responseJSON && xhr.responseJSON.error ? xhr.responseJSON.error.code : "";
            if (code === "auth") {
                return gettext("The API key was rejected or lacks permissions.");
            }
            if (code === "tls") {
                return gettext("TLS/certificate error. Check the certificate or disable certificate verification.");
            }
            if (code === "not_reachable" || code === "invalid_url" || code === "bad_request") {
                return gettext("FilaMan is not reachable. Check the address and the network.");
            }
            return gettext("The locations could not be loaded.");
        };

        var formCredentials = function (extra) {
            var s = plug();
            return _.extend(
                {
                    url: s.url() || "",
                    api_key: self.apiKeyInput() || "",
                    verify_tls: !!s.verify_tls()
                },
                extra || {}
            );
        };

        self.lookupLocations = function () {
            self.locLoading(true);
            self.locStatus(null);
            return OctoPrint.postJson(baseUrl() + "locations/lookup", formCredentials())
                .done(function (resp) {
                    self.locations((resp && resp.locations) || []);
                    self.locStatusOk(true);
                    self.locStatus(
                        _.sprintf(gettext("%(count)d locations loaded."), {
                            count: ((resp && resp.locations) || []).length
                        })
                    );
                })
                .fail(function (xhr) {
                    self.locStatusOk(false);
                    self.locStatus(locErrorText(xhr));
                })
                .always(function () {
                    self.locLoading(false);
                });
        };

        self.canCreateLocation = ko.pureComputed(function () {
            return $.trim(self.newLocationName() || "") !== "" && !self.locLoading();
        });

        self.createLocation = function () {
            if (!self.canCreateLocation()) return;
            self.locLoading(true);
            self.locStatus(null);
            OctoPrint.postJson(
                baseUrl() + "locations/create",
                formCredentials({name: $.trim(self.newLocationName())})
            )
                .done(function (resp) {
                    var loc = resp && resp.location;
                    var created = !!(resp && resp.created);
                    self.newLocationName("");
                    var finish = function () {
                        if (loc) plug().location_id(loc.id);
                        self.locStatusOk(true);
                        self.locStatus(
                            created
                                ? gettext("Location created.")
                                : gettext("Location already existed and was selected.")
                        );
                    };
                    self.locLoading(false);
                    self.lookupLocations().always(function () {
                        var msg = self.locStatus();
                        finish();
                        if (!self.locStatusOk()) self.locStatus(msg);
                    });
                })
                .fail(function (xhr) {
                    self.locLoading(false);
                    self.locStatusOk(false);
                    self.locStatus(locErrorText(xhr));
                });
        };

        self.readTools = function () {
            self.toolsLoading(true);
            self.toolsStatus(null);
            self.requestState().always(function () {
                var n = self.tools().length;
                self.toolsLoading(false);
                self.toolsStatus(
                    n === 1
                        ? gettext("1 tool found in the current printer profile.")
                        : _.sprintf(gettext("%(count)d tools found in the current printer profile."), {count: n})
                );
            });
        };

        self.runTest = function () {
            var s = plug();
            self.testing(true);
            self.testResult(null);
            OctoPrint.postJson(baseUrl() + "test", {
                url: s.url() || "",
                api_key: self.apiKeyInput() || "",
                verify_tls: !!s.verify_tls()
            })
                .done(function (resp) {
                    self.testOk(!!(resp && resp.ok));
                    self.testResult(self.testResultText(resp ? resp.code : "error"));
                    if (resp && resp.ok) self.lookupLocations();
                })
                .fail(function (xhr) {
                    self.testOk(false);
                    self.testResult(
                        xhr && xhr.status === 403
                            ? gettext("You do not have permission for this action.")
                            : gettext("The connection test failed.")
                    );
                })
                .always(function () {
                    self.testing(false);
                });
        };

        self.onSettingsShown = function () {
            self.apiKeyInput("");
            self.testResult(null);
            self.locStatus(null);
            self.toolsStatus(null);
            self.newLocationName("");
            self.requestState();
            self.loadLocations();
        };

        self.onSettingsHidden = function () {
            self.apiKeyInput("");
            self.testResult(null);
        };

        self.onSettingsBeforeSave = function () {
            var s = plug();
            if (!s) return;
            // always the typed value; empty string means "keep the stored key"
            s.api_key(self.apiKeyInput() || "");
            var interval = parseInt(s.autoset_interval(), 10);
            if (!isFinite(interval)) interval = 5;
            s.autoset_interval(Math.min(60, Math.max(2, interval)));
            var tool = parseInt(s.autoset_tool(), 10);
            s.autoset_tool(isFinite(tool) && tool >= 0 ? tool : 0);
            var margin = parseFloat(s.warn_low_margin_g());
            s.warn_low_margin_g(isFinite(margin) && margin >= 0 ? margin : 0);
            var dev = s.autoset_device_id();
            dev = dev === null || dev === undefined ? "" : String($.trim(dev));
            s.autoset_device_id(dev === "" ? null : dev);
        };

        // -------------------------------------------------------- pre-print check

        var problemLine = function (p, req) {
            var t = _.find(req.tools || [], function (x) {
                return x.tool === p.tool;
            }) || {};
            var tool = self.toolLabel(p.tool);
            switch (p.code) {
                case "no_spool":
                    return _.sprintf(gettext("%(tool)s: no spool selected."), {tool: tool});
                case "not_enough":
                    return _.sprintf(
                        gettext("%(tool)s: needs about %(need)s, only %(have)s left."),
                        {
                            tool: tool,
                            need: self.formatWeight(t.weight_g),
                            have: self.formatWeight(t.remaining_g)
                        }
                    );
                case "unknown_remaining":
                    return _.sprintf(
                        gettext("%(tool)s: the remaining weight of the spool is unknown."),
                        {tool: tool}
                    );
            }
            return tool + ": " + String(p.code);
        };

        self.onBeforePrintStart = function (callback, data) {
            if (!self.checkBeforePrint() || !self.configured() || !self.canRead()) {
                return undefined;
            }
            var settled = false;
            var timer = setTimeout(function () {
                if (settled) return;
                settled = true;
                callback();
            }, 5000);
            var url = baseUrl() + "requirements";
            if (data && data.path) {
                url +=
                    "?origin=" +
                    encodeURIComponent(data.origin || "local") +
                    "&path=" +
                    encodeURIComponent(data.path);
            }
            OctoPrint.get(url, {timeout: 5000})
                .done(function (req) {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer);
                    if (!req || !req.available || !(req.problems || []).length) {
                        callback();
                        return;
                    }
                    var body = $("<div></div>");
                    body.append(
                        $("<p></p>").text(
                            gettext("The filament check found problems for this print:")
                        )
                    );
                    var ul = $("<ul></ul>");
                    _.each(req.problems, function (p) {
                        ul.append($("<li></li>").text(problemLine(p, req)));
                    });
                    body.append(ul);
                    showConfirmationDialog({
                        title: gettext("Filament check"),
                        html: body,
                        proceed: gettext("Print anyway"),
                        cancel: gettext("Cancel"),
                        proceedClass: "warning",
                        onproceed: function () {
                            callback();
                        }
                    });
                })
                .fail(function () {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer);
                    callback();
                });
            return false;
        };

        // ------------------------------------------------------- plugin messages

        var noticeText = function (code, d) {
            d = d || {};
            switch (code) {
                case "usage_no_spool":
                    return _.sprintf(
                        gettext("%(tool)s used %(length)s of filament but has no spool selected. The usage was not booked."),
                        {tool: self.toolLabel(d.tool), length: self.formatLength(d.length_mm)}
                    );
                case "usage_uncertain":
                    return _.sprintf(
                        gettext("It is unknown whether the usage for spool #%(spool)s was booked. Please check the FilaMan queue in the sidebar."),
                        {spool: d.spool_id}
                    );
                case "usage_failed":
                    if (d.spool_id === null || d.spool_id === undefined) {
                        return gettext(
                            "The usage could not be saved on the OctoPrint host yet. It is tried again at the next booking. Check disk space and permissions of the plugin data folder."
                        );
                    }
                    return _.sprintf(
                        gettext("Booking the usage for spool #%(spool)s failed. Please check the FilaMan queue in the sidebar."),
                        {spool: d.spool_id}
                    );
                case "move_failed":
                    return _.sprintf(
                        gettext("Moving spool #%(spool)s to its location failed. The selection was kept."),
                        {spool: d.spool_id}
                    );
                case "autoset_assigned":
                    return _.sprintf(
                        gettext("Spool #%(spool)s from the scale was assigned to %(tool)s."),
                        {spool: d.spool_id, tool: self.toolLabel(d.tool)}
                    );
                case "spool_missing":
                    return _.sprintf(
                        gettext("Spool #%(spool)s of %(tool)s no longer exists in FilaMan. The selection was kept."),
                        {spool: d.spool_id, tool: self.toolLabel(d.tool)}
                    );
            }
            return null;
        };

        self.onDataUpdaterPluginMessage = function (plugin, data) {
            if (plugin !== BLUEPRINT || !data) return;
            if (data.type === "state") {
                scheduleStateReload();
            } else if (data.type === "notice") {
                var text = noticeText(data.code, data.data);
                if (text === null) return;
                var level = data.level === "error" ? "error" : data.level === "warning" ? "notice" : "info";
                notify(level, text, level === "info");
            }
        };

        // --------------------------------------------------------------- lifecycle

        self.onStartupComplete = function () {
            self.requestState();
        };
        self.onUserLoggedIn = function () {
            self.requestState();
        };
        self.onUserLoggedOut = function () {
            self.fromState({configured: false, tools: [], queue: {pending: 0, entries: []}});
        };
        self.onDataUpdaterReconnect = function () {
            self.requestState();
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: FilamanViewModel,
        dependencies: [
            "loginStateViewModel",
            "settingsViewModel",
            "accessViewModel"
        ],
        elements: [
            "#sidebar_plugin_filaman_wrapper",
            "#settings_plugin_filaman",
            "#plugin_filaman_spool_modal"
        ]
    });
});
