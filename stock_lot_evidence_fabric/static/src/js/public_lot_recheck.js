(() => {
    const form = document.querySelector("form[data-auto-verify]");
    if (!form) {
        return;
    }
    document.getElementById("verificando-fabric").hidden = false;
    form.querySelector("button[name='verify_all']").click();
})();
