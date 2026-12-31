<template>
  <cv-grid full-width>
    <cv-row>
      <cv-column class="page-title">
        <h2>{{ $t("settings.title") }}</h2>
      </cv-column>
    </cv-row>
    <cv-row>
      <cv-column :lg="12">
        <NsInlineNotification
          v-if="error"
          kind="error"
          :title="$t('error.error')"
          :description="error"
          :show-close-button="false"
        />
        <cv-form v-if="form" @submit.prevent="save">
          <fieldset :disabled="busy">
            <legend>{{ $t("settings.server") }}</legend>
            <template v-if="clusterProfileStaged">
              <p>{{ $t("settings.cluster_profile_note") }}</p>
              <cv-select
                v-model="form.cluster_role"
                :label="$t('settings.cluster_role')"
                :invalid-message="fieldErrors.cluster_role"
              >
                <cv-select-option
                  v-for="role in ['all', 'front', 'mta', 'core']"
                  :key="role"
                  :value="role"
                >
                  {{ $t(`settings.cluster_role_${role}`) }}
                </cv-select-option>
              </cv-select>
            </template>
            <NsTextInput
              v-for="field in serverFields"
              :key="field"
              :ref="field"
              v-model.trim="form[field]"
              :label="$t(`settings.${field}`)"
              :invalid-message="fieldErrors[field]"
            />
            <NsCheckbox
              v-for="field in ['http2https', 'lets_encrypt']"
              :key="field"
              v-model="form[field]"
              :label="$t(`settings.${field}`)"
            />
            <cv-link
              v-if="adminLink"
              :href="adminLink"
              target="_blank"
              rel="noopener noreferrer"
            >
              {{ $t("status.open_webapp") }}
            </cv-link>
            <p v-if="hasWebmailSecret">
              {{ $t("settings.webmail_secret_set") }}
            </p>
          </fieldset>
          <fieldset :disabled="busy">
            <legend>{{ $t("settings.protocols") }}</legend>
            <p>{{ $t("settings.legacy_note") }}</p>
            <NsCheckbox
              v-for="field in visibleFeatures"
              :key="field"
              v-model="form.features[field]"
              :label="$t(`settings.${field}`)"
            />
            <template v-if="!clusterProfileStaged">
              <p>{{ $t("settings.dav_note") }}</p>
              <NsCheckbox
                v-for="field in ['disable_caldav', 'disable_carddav']"
                :key="field"
                v-model="form[field]"
                :label="$t(`settings.${field}`)"
              />
            </template>
          </fieldset>
          <fieldset :disabled="busy">
            <legend>{{ $t("settings.ports") }}</legend>
            <p>{{ $t("settings.ports_note") }}</p>
            <p v-if="!hasMailCertificate">
              {{ $t("settings.mail_certificate_note") }}
            </p>
            <NsTextInput
              v-for="(_, name) in form.mail_ports"
              :key="name"
              :ref="`mail_ports.${name}`"
              v-model.number="form.mail_ports[name]"
              type="number"
              :label="$t(`settings.port_${name}`)"
              :invalid-message="fieldErrors[`mail_ports.${name}`]"
            />
          </fieldset>
          <fieldset v-if="!clusterProfileStaged" :disabled="busy">
            <legend>{{ $t("settings.directory") }}</legend>
            <p>{{ $t("settings.directory_note") }}</p>
            <cv-select
              v-for="(options, field) in sources"
              :key="field"
              v-model="form[field]"
              :label="$t(`settings.${field}`)"
            >
              <cv-select-option
                v-for="option in options"
                :key="option"
                :value="option"
              >
                {{ $t(`settings.${option}`) }}
              </cv-select-option>
            </cv-select>
            <NsTextInput
              v-if="
                form.ldap_source === 'ns8_account_domain' ||
                form.oidc_source === 'ns8_idp'
              "
              ref="user_domain"
              v-model.trim="form.user_domain"
              :label="$t('settings.user_domain')"
              :invalid-message="fieldErrors.user_domain"
            />
            <template v-if="form.oidc_source === 'ns8_idp'">
              <cv-select
                v-model="form.oidc_provider"
                :label="$t('settings.oidc_provider')"
              >
                <cv-select-option value="">{{
                  $t("settings.choose")
                }}</cv-select-option>
                <cv-select-option
                  v-for="provider in providers"
                  :key="provider.module_uuid"
                  :value="provider.module_uuid"
                >
                  {{ provider.host }}
                </cv-select-option>
              </cv-select>
              <NsTextInput
                ref="oidc_audience"
                v-model.trim="form.oidc_audience"
                :label="$t('settings.oidc_audience')"
                :invalid-message="fieldErrors.oidc_audience"
              />
            </template>
          </fieldset>
          <fieldset v-if="!clusterProfileStaged" :disabled="busy">
            <legend>{{ $t("settings.smarthost") }}</legend>
            <cv-select
              v-model="form.smarthost.mode"
              :label="$t('settings.relay_mode')"
            >
              <cv-select-option
                v-for="mode in ['none', 'cluster', 'manual']"
                :key="mode"
                :value="mode"
              >
                {{ $t(`settings.${mode}`) }}
              </cv-select-option>
            </cv-select>
            <template v-if="form.smarthost.mode === 'manual'">
              <NsTextInput
                v-for="field in ['host', 'port', 'username']"
                :key="field"
                :ref="`smarthost.${field}`"
                v-model.trim="form.smarthost[field]"
                :type="field === 'port' ? 'number' : 'text'"
                :label="$t(`settings.relay_${field}`)"
                :invalid-message="fieldErrors[`smarthost.${field}`]"
              />
              <cv-select
                v-model="form.smarthost.tls"
                :label="$t('settings.relay_tls')"
              >
                <cv-select-option
                  v-for="tls in ['none', 'starttls', 'implicit']"
                  :key="tls"
                  :value="tls"
                >
                  {{ $t(`settings.${tls}`) }}
                </cv-select-option>
              </cv-select>
              <p>
                {{
                  $t(
                    hasRelayPassword
                      ? "settings.relay_password_set"
                      : "settings.relay_password_note"
                  )
                }}
              </p>
            </template>
          </fieldset>
          <NsButton
            kind="primary"
            type="submit"
            :icon="Save20"
            :loading="busy"
            :disabled="busy"
          >
            {{ $t("settings.save") }}
          </NsButton>
        </cv-form>
        <NsProgressBar v-else-if="busy" :indeterminate="true" />
      </cv-column>
    </cv-row>
  </cv-grid>
</template>

<script>
import { mapState } from "vuex";
import {
  TaskService,
  UtilService,
  IconService,
  PageTitleService,
} from "@nethserver/ns8-ui-lib";

export default {
  name: "Settings",
  mixins: [TaskService, UtilService, IconService, PageTitleService],
  pageTitle() {
    return this.$t("settings.title") + " - " + this.appName;
  },
  data() {
    return {
      form: null,
      adminLink: "",
      clusterProfileStaged: false,
      busy: false,
      error: "",
      fieldErrors: {},
      providers: [],
      hasRelayPassword: false,
      hasWebmailSecret: false,
      hasMailCertificate: false,
      stopListening: null,
      serverFields: [
        "host",
        "mail_domain",
        "hostname",
        "admin_url",
        "webmail_url",
      ],
      featureFields: [
        "jmap",
        "smtp",
        "submission",
        "imap",
        "pop3",
        "sieve",
        "caldav",
        "carddav",
        "webdav",
        "cluster_relay",
      ],
      sources: {
        ldap_source: ["none", "ns8_account_domain", "external"],
        oidc_source: ["none", "ns8_idp", "external"],
      },
    };
  },
  computed: {
    ...mapState(["instanceName", "core", "appName"]),
    visibleFeatures() {
      return this.clusterProfileStaged
        ? this.featureFields.filter(
            (field) =>
              !["caldav", "carddav", "webdav", "cluster_relay"].includes(field)
          )
        : this.featureFields;
    },
  },
  created() {
    this.task("get-configuration", {});
  },
  beforeDestroy() {
    if (this.stopListening) this.stopListening();
  },
  methods: {
    save() {
      const data = {
        ...this.form,
        features: {
          ...this.form.features,
          ldap_integration: this.form.ldap_source !== "none",
          oidc_integration: this.form.oidc_source !== "none",
        },
        mail_ports: Object.fromEntries(
          Object.entries(this.form.mail_ports).map(([name, port]) => [
            name,
            Number(port),
          ])
        ),
        smarthost: {
          ...this.form.smarthost,
          port: Number(this.form.smarthost.port),
        },
      };
      this.task("configure-module", data);
    },
    async task(action, data) {
      this.busy = true;
      this.error = "";
      this.fieldErrors = {};
      const eventId = this.getUuid();
      const events = ["completed", "aborted", "validation-failed"].map(
        (event) => `${action}-${event}-${eventId}`
      );
      const finish = () => {
        events.forEach((event) => this.core.$root.$off(event));
        this.stopListening = null;
        this.busy = false;
      };
      this.stopListening = finish;
      this.core.$root.$once(events[0], (_, result) => {
        finish();
        const {
          configured,
          cluster_profile_staged: clusterProfileStaged,
          oidc_providers: providers,
          has_smarthost_password: hasRelayPassword,
          has_webmail_client_secret: webmailSecret,
          has_mail_certificate: mailCertificate,
          ...form
        } = result.output;
        this.form = form;
        this.clusterProfileStaged = clusterProfileStaged;
        this.providers = providers;
        this.hasRelayPassword = hasRelayPassword;
        this.hasWebmailSecret = webmailSecret;
        this.hasMailCertificate = mailCertificate;
        this.adminLink = configured ? form.admin_url : "";
      });
      this.core.$root.$once(events[1], () => {
        finish();
        this.error = this.$t("error.generic_error");
      });
      this.core.$root.$once(events[2], (errors) => {
        finish();
        const messages = [];
        for (const entry of errors || []) {
          const field = entry.parameter || entry.field;
          const key = `settings.${entry.error}`;
          const message = this.$te(key, "en")
            ? this.$t(key)
            : this.$t("error.validation_error");
          this.$set(this.fieldErrors, field, message);
          if (!messages.includes(message)) messages.push(message);
        }
        this.error = messages.join(" ") || this.$t("error.validation_error");
      });
      try {
        await this.createModuleTaskForApp(this.instanceName, {
          action,
          data,
          extra: {
            title: this.$t(`action.${action}`),
            eventId,
            isNotificationHidden: action === "get-configuration",
          },
        });
      } catch (error) {
        finish();
        this.error = this.getErrorMessage(error);
      }
    },
  },
};
</script>

<style scoped>
fieldset {
  border: 0;
  margin: 0 0 1.5rem;
  padding: 0;
  display: grid;
  gap: 0.75rem;
}

legend {
  font-size: 1.25rem;
  margin-bottom: 0.75rem;
}
</style>
