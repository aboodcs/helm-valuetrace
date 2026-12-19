{{- define "offline-helpers.name" -}}
{{ default .Chart.Name .Values.nameOverride }}
{{- end -}}
{{- define "offline-helpers.labels" -}}
{{ toYaml .Values.labels }}
{{- end -}}
