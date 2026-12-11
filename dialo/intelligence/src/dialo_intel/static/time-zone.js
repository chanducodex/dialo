/* Profile: fill the time zone suggestions with the zone names this browser knows (Intl), so a person picks one
   instead of typing it. The server still checks the name. */
(function () {
  "use strict";

  function zoneNames() {
    if (typeof Intl === "undefined" || typeof Intl.supportedValuesOf !== "function") {
      return [];
    }
    try {
      return Intl.supportedValuesOf("timeZone");
    } catch (error) {
      return [];
    }
  }

  function fill(list) {
    var names = zoneNames();
    var fragment = document.createDocumentFragment();
    names.forEach(function (name) {
      var option = document.createElement("option");
      option.value = name;
      fragment.appendChild(option);
    });
    list.replaceChildren(fragment);
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("datalist[data-time-zones]").forEach(fill);
  });
})();
