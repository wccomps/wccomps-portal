/**
 * Reset Password for one team (admin/includes/team_password_reset.html). The component's root carries
 * data-url, the team's admin_team_action URL.
 */
document.addEventListener('alpine:init', () => {
    Alpine.data('teamPasswordReset', () => compose(actionMixin(), {
        passwordResult: null,

        async resetPassword() {
            this.passwordResult = null;
            // No reload: the new password stays on screen until you leave the page
            const result = await this.doAction('reset_password', {}, { reload: false, url: this.$root.dataset.url });
            if (result?.password) this.passwordResult = result;
            if (result && result.members_unlinked) window.dispatchEvent(new CustomEvent('members-unlinked'));
        },
    }));
});
