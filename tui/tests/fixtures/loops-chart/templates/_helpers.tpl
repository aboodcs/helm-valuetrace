{{- define "loops.helper" -}}
{{- with .Values }}{{- range $i := until (int (get . "viaHelper")) }}h{{ $i }}-{{ end }}{{- end }}
{{- end -}}
