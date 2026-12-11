import calendar as _calendar
import logging
from datetime import date, timedelta

import holidays
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from .models import (
    CareerPlan,
    Employee,
    EventTypes,
    NotificationLog,
    NotificationRecipient,
    NotificationRule,
    Training,
    Vacation,
)
from .models.training import format_minutes

VACATION_DAYS_PER_PERIOD = 30
VACATION_DUE_NOTICE_MONTHS = 4
# Fracionamento (CLT art. 134 §1º): até 3 partes, uma com 14+ dias e as demais com 5+.
VACATION_MAX_PARTS = 3
VACATION_MIN_PART_DAYS = 5
VACATION_MIN_MAIN_PART_DAYS = 14
# Abono pecuniário (CLT art. 143): no máximo 1/3 do período.
VACATION_MAX_CASH_BONUS_DAYS = VACATION_DAYS_PER_PERIOD // 3
# Início do controle de férias no sistema: períodos aquisitivos iniciados antes
# disso já foram resolvidos fora dele.
VACATION_TRACKING_START = date(2025, 2, 1)


def get_vacation_periods(employee: Employee, today: date | None = None, vacations=None) -> list[dict]:
    """
    Períodos aquisitivos do funcionário e as férias de cada um, pela CLT
    (arts. 130, 134, 137 e 143). Sempre 30 dias por período (faltas
    injustificadas ficam fora do sistema).

    O n-ésimo período aquisitivo termina na véspera do n-ésimo aniversário de
    admissão, e as férias dele devem ser concedidas nos 12 meses seguintes
    (de 'window_start' a 'deadline'). Cada férias abate do período mais antigo
    que ainda tem dias, como o RH faz na prática, e o abono vende o que sobrou
    do período, encerrando-o.

    O histórico anterior ao sistema não é cadastrado, então contam como
    quitados ('is_settled') os períodos iniciados antes de
    VACATION_TRACKING_START e os anteriores ao das primeiras férias
    cadastradas. Férias que começaram antes do primeiro período controlado
    ficam só no histórico e não abatem saldo.

    'balance' só desconta férias que já começaram (as agendadas ainda podem
    mudar); 'free_days' desconta também as agendadas e é o que as validações
    usam. A lista termina no período que ainda está sendo adquirido.
    """
    if not employee.hire_date:
        return []

    today = today or timezone.localdate()
    if vacations is None:
        # all() aproveita prefetch_related('vacations') no cron.
        vacations = employee.vacations.all()
    settled_count = 0
    while employee.hire_date + relativedelta(years=settled_count) < VACATION_TRACKING_START:
        settled_count += 1
    if settled_count:
        tracked_from = employee.hire_date + relativedelta(years=settled_count + 1)
        vacations = [v for v in vacations if v.start_date >= tracked_from]
    vacations = sorted(vacations, key=lambda v: (v.start_date, v.pk or 0))

    periods = []

    def add_period():
        n = len(periods)
        window_start = employee.hire_date + relativedelta(years=n + 1)
        periods.append({
            'number': n + 1,
            'start': employee.hire_date + relativedelta(years=n),
            'end': window_start - timedelta(days=1),
            'window_start': window_start,
            'deadline': employee.hire_date + relativedelta(years=n + 2) - timedelta(days=1),
            'vacations': [],
            'days': 0,
            'has_cash_bonus': False,
            'is_settled': False,
        })
        return periods[-1]

    if vacations:
        # Período em concessão quando as primeiras férias começaram.
        first_period = max(1, relativedelta(vacations[0].start_date, employee.hire_date).years)
        settled_count = max(settled_count, first_period - 1)
    for _ in range(settled_count):
        add_period()['is_settled'] = True

    for vacation in vacations:
        period = next(
            (p for p in periods
             if not p['is_settled'] and not p['has_cash_bonus'] and p['days'] < VACATION_DAYS_PER_PERIOD),
            None,
        ) or add_period()
        period['vacations'].append(vacation)
        period['days'] += vacation.vacation_duration
        period['has_cash_bonus'] = period['has_cash_bonus'] or vacation.cash_bonus

    while not periods or periods[-1]['window_start'] <= today:
        add_period()

    for p in periods:
        p['is_acquired'] = today >= p['window_start']
        p['notice_date'] = p['deadline'] - relativedelta(months=VACATION_DUE_NOTICE_MONTHS)
        # Proporcional do período em andamento: 2,5 dias por mês, contando
        # como mês a fração de 15 dias ou mais (art. 146). Só informativo.
        p['accrued_days'] = 0
        if not p['is_acquired'] and today >= p['start']:
            elapsed = relativedelta(today, p['start'])
            months = elapsed.months + (1 if elapsed.days >= 15 else 0)
            p['accrued_days'] = months * VACATION_DAYS_PER_PERIOD / 12
        if p['is_settled']:
            p.update(sold_days=0, balance=0, scheduled_days=0, free_days=0, is_due=False, expired_days=0)
            continue

        p['sold_days'] = max(0, VACATION_DAYS_PER_PERIOD - p['days']) if p['has_cash_bonus'] else 0
        started = [v for v in p['vacations'] if v.start_date <= today]
        used = sum(v.vacation_duration for v in started)
        if any(v.cash_bonus for v in started):
            used += p['sold_days']
        p['balance'] = max(0, VACATION_DAYS_PER_PERIOD - used)
        p['scheduled_days'] = sum(v.vacation_duration for v in p['vacations'] if v.start_date > today)
        p['free_days'] = max(0, VACATION_DAYS_PER_PERIOD - p['days'] - p['sold_days'])
        # Dentro dos 4 meses finais e sem as férias cadastradas: sai o aviso.
        p['is_due'] = p['free_days'] > 0 and p['notice_date'] <= today <= p['deadline']
        # Dias não iniciados até o prazo são pagos em dobro (art. 137).
        in_time = sum(v.vacation_duration for v in p['vacations'] if v.start_date <= p['deadline'])
        p['expired_days'] = (
            max(0, VACATION_DAYS_PER_PERIOD - p['sold_days'] - in_time) if today > p['deadline'] else 0
        )

    return periods


def get_vacation_deadline(employee: Employee, today: date | None = None) -> dict | None:
    """
    Vencimento das férias do período em concessão (CLT art. 134), usado no
    aviso "Férias a Vencer". O aviso sai 4 meses antes do vencimento, a menos
    que as férias desse período já estejam todas cadastradas (somando as
    partes e o abono).

    Só a janela atual é avaliada, então períodos já vencidos não geram aviso.
    Retorna None para quem não tem admissão, já foi desligado ou ainda não
    completou o primeiro ano.
    """
    if not employee.hire_date or employee.termination_date:
        return None

    today = today or timezone.localdate()
    years_of_service = relativedelta(today, employee.hire_date).years

    if years_of_service < 1:
        return None

    period = get_vacation_periods(employee, today)[years_of_service - 1]
    return {
        'window_start': period['window_start'],
        'deadline': period['deadline'],
        'notice_date': period['notice_date'],
        'is_due': period['free_days'] > 0 and today >= period['notice_date'],
    }


def _vacation_start_blocker(start: date) -> date | None:
    """Domingo ou feriado nos 2 dias seguintes ao início (CLT art. 134 §3º)."""
    br_holidays = holidays.Brazil(years=[start.year, start.year + 1])
    for day in (start + timedelta(days=1), start + timedelta(days=2)):
        if day.weekday() == 6 or day in br_holidays:
            return day
    return None


def validate_vacation(vacation: Vacation) -> tuple[dict, dict | None]:
    """
    Regras da CLT para cadastrar ou editar férias (arts. 130, 134 e 143).

    Retorna ({campo: mensagem}, período em que as férias caem). Cada mensagem
    diz em uma linha o que não pode e por quê.
    """
    employee = vacation.employee
    start, duration = vacation.start_date, vacation.vacation_duration
    end = start + timedelta(days=duration - 1)

    if not employee.hire_date:
        return {'employee': 'Cadastre a data de admissão do funcionário para calcular o período de férias.'}, None

    if employee.termination_date and end > employee.termination_date:
        return {'start_date': f'Funcionário desligado em {employee.termination_date:%d/%m/%Y}: as férias precisam terminar antes.'}, None

    others = [v for v in employee.vacations.all() if vacation.pk is None or v.pk != vacation.pk]
    for other in others:
        other_end = other.start_date + timedelta(days=other.vacation_duration - 1)
        if start <= other_end and other.start_date <= end:
            return {'start_date': f'Já há férias de {other.start_date:%d/%m/%Y} a {other_end:%d/%m/%Y} nesse intervalo.'}, None

    blocker = _vacation_start_blocker(start)
    if blocker:
        reason = 'domingo' if blocker.weekday() == 6 else 'feriado'
        return {'start_date': f'Não pode começar nos 2 dias antes de domingo ou feriado ({blocker:%d/%m} é {reason}, CLT art. 134 §3º).'}, None

    periods = get_vacation_periods(employee, vacations=others + [vacation])
    period = next((p for p in periods if any(v is vacation for v in p['vacations'])), None)
    if period is None:
        # Férias de período anterior ao controle no sistema: só histórico.
        return {}, None
    label = f"{period['start']:%d/%m/%Y} a {period['end']:%d/%m/%Y}"

    if start < period['window_start']:
        return {'start_date': f"Só a partir de {period['window_start']:%d/%m/%Y}, quando fecha os 12 meses do período {label} (CLT art. 130)."}, period

    free_before = VACATION_DAYS_PER_PERIOD - (period['days'] - duration)
    if duration > free_before:
        return {'vacation_duration': f'Restam {free_before} dias no período {label} (máximo de 30 por período).'}, period

    if duration < VACATION_MIN_PART_DAYS:
        return {'vacation_duration': 'Cada parte precisa ter pelo menos 5 dias (CLT art. 134 §1º).'}, period

    parts = len(period['vacations'])
    if parts > VACATION_MAX_PARTS:
        return {'vacation_duration': f'O período {label} já tem 3 partes, o máximo permitido (CLT art. 134 §1º).'}, period

    remaining = free_before - duration
    bonus_parts = sum(1 for v in period['vacations'] if v.cash_bonus)

    if vacation.cash_bonus:
        if bonus_parts > 1:
            return {'cash_bonus': f'O período {label} já tem abono.'}, period
        if remaining == 0:
            return {'cash_bonus': 'Não sobra saldo no período para vender.'}, period
        if remaining > VACATION_MAX_CASH_BONUS_DAYS:
            return {'cash_bonus': f'Sobrariam {remaining} dias, e só é possível vender até 10 (1/3, CLT art. 143).'}, period

    # Se o período se encerra aqui, alguma parte precisa ter 14 dias ou mais.
    has_main_part = any(v.vacation_duration >= VACATION_MIN_MAIN_PART_DAYS for v in period['vacations'])
    if not has_main_part and (bonus_parts or parts == VACATION_MAX_PARTS or remaining < VACATION_MIN_MAIN_PART_DAYS):
        return {'vacation_duration': 'Uma das partes precisa ter pelo menos 14 dias (CLT art. 134 §1º).'}, period

    # Sobra que não poderia mais ser tirada: só resta vender (abono) ou ajustar.
    if remaining and not bonus_parts:
        if parts == VACATION_MAX_PARTS:
            return {'vacation_duration': f'Sobrariam {remaining} dias após a 3ª parte: ajuste a duração ou marque o abono.'}, period
        if remaining < VACATION_MIN_PART_DAYS:
            return {'vacation_duration': f'Sobrariam {remaining} dias, menos que os 5 de uma parte: ajuste a duração ou marque o abono.'}, period

    return {}, period


def get_events_for_notification() -> list[dict]:
    """
    Iterates through active notification rules, calculates the target date based on
    the advance notice of each rule, and returns a standardized list of events.
    """
    today = timezone.localdate()
    events_to_notify = []

    active_rules = NotificationRule.objects.filter(is_active=True)

    for rule in active_rules:

        target_date = today + timedelta(days=rule.days_in_advance)
        
        if rule.event_type == EventTypes.BIRTHDAY:
            employees = Employee.objects.filter(
                birth_date__month=target_date.month,
                birth_date__day=target_date.day,
                termination_date__isnull=True
            )
            for emp in employees:
                events_to_notify.append({
                    'event_type': rule.event_type,
                    'rule': rule,
                    'employee': emp,
                    'related_object': emp,
                    'event_date': date(target_date.year, target_date.month, target_date.day),
                    'reference_year': target_date.year
                })

        elif rule.event_type == EventTypes.COMPANY_ANNIVERSARY:
            employees = Employee.objects.filter(
                hire_date__month=target_date.month,
                hire_date__day=target_date.day,
                termination_date__isnull=True
            )
            for emp in employees:
                events_to_notify.append({
                    'event_type': rule.event_type,
                    'rule': rule,
                    'employee': emp,
                    'related_object': emp,
                    'event_date': date(target_date.year, target_date.month, target_date.day),
                    'reference_year': target_date.year
                })

        elif rule.event_type == EventTypes.VACATION_START:
            vacations = Vacation.objects.filter(
                start_date=target_date
            ).select_related('employee')
            
            for vacation in vacations:
                events_to_notify.append({
                    'event_type': rule.event_type,
                    'rule': rule,
                    'employee': vacation.employee,
                    'related_object': vacation,
                    'event_date': vacation.start_date,
                    'reference_year': vacation.start_date.year
                })

        elif rule.event_type == EventTypes.VACATION_DUE:
            # A antecedência é fixa (4 meses antes do vencimento), não usa
            # days_in_advance. Avisa a partir da data do aviso até o vencimento,
            # para não perder o aviso se o cron falhar num dia; o NotificationLog
            # (ano do vencimento) garante um único e-mail por período.
            employees = Employee.objects.filter(
                termination_date__isnull=True,
                hire_date__isnull=False,
            ).select_related('department').prefetch_related('vacations')
            for emp in employees:
                vacation = get_vacation_deadline(emp, today)
                if not vacation or not vacation['is_due']:
                    continue
                deadline = vacation['deadline'].strftime('%d/%m/%Y')
                events_to_notify.append({
                    'event_type': rule.event_type,
                    'rule': rule,
                    'employee': emp,
                    'related_object': emp,
                    'event_date': vacation['deadline'],
                    'reference_year': vacation['deadline'].year,
                    'custom_subject': f"Aviso RH: FÉRIAS PARA VENCER em {deadline} - {emp.name}",
                    'custom_body': (
                        f"Olá,\n\n"
                        f"O(a) colaborador(a) {emp.name} tem FÉRIAS PARA VENCER em {deadline}.\n\n"
                        f"Prazo para concessão: {vacation['window_start'].strftime('%d/%m/%Y')} a {deadline}\n"
                        f"Setor: {emp.department or '-'}\n\n"
                        f"Programe as férias antes do vencimento para evitar o pagamento em dobro (CLT, art. 137)."
                    ),
                })

        elif rule.event_type == EventTypes.CONTRACT_END:
            employees = Employee.objects.filter(
                contract_end_date=target_date,
                termination_date__isnull=True,
            )
            for emp in employees:
                events_to_notify.append({
                    'event_type': rule.event_type,
                    'rule': rule,
                    'employee': emp,
                    'related_object': emp,
                    'event_date': emp.contract_end_date,
                    'reference_year': emp.contract_end_date.year,
                    'custom_subject': f"Aviso RH: Fim de contrato ({emp.job_title}) - {emp.name}",
                    'custom_body': (
                        f"Olá,\n\n"
                        f"O contrato por prazo determinado do(a) colaborador(a) {emp.name} "
                        f"termina em {emp.contract_end_date}.\n\n"
                        f"Cargo: {emp.job_title}\n"
                        f"Setor: {emp.department}\n\n"
                        f"Avalie a renovação ou o desligamento antes dessa data."
                    ),
                })

        elif rule.event_type == EventTypes.TRAINING_DUE:
            # NOTE: Training model does not have a 'due_date' or per-employee FK.
            # This handler is intentionally left as a no-op until those fields are added.
            pass

    return events_to_notify

def get_active_recipients_queryset_for_rule(rule) -> QuerySet:
    """
    Returns the QuerySet of active recipients who should receive a specific rule.
    A recipient is included if:
    1. is_active=True AND (receive_all_events=True OR the rule is in subscribed_rules)
    """
    return NotificationRecipient.objects.filter(
        Q(is_active=True) & 
        (Q(receive_all_events=True) | Q(subscribed_rules=rule))
    ).distinct()


def get_recipients_for_event(event: dict) -> list[str]:
    """
    Processes the event dictionary (generated in Step 2) and returns a flat,
    unique list of emails that should receive the notification.
    """
    rule = event.get('rule')

    if not rule:
        return []

    recipients_qs = get_active_recipients_queryset_for_rule(rule)

    raw_emails = recipients_qs.values_list('email', flat=True)

    unique_emails = list({email.strip().lower() for email in raw_emails if email})
    
    return unique_emails

logger = logging.getLogger(__name__)

def process_notifications(dry_run: bool = False) -> None:
    """
    Função orquestradora: Busca todos os eventos pendentes e processa individualmente.
    Resiliente: O erro de um evento não interrompe o fluxo dos demais.
    """
    events = get_events_for_notification()
    
    if not events:
        logger.info("Nenhum evento pendente para notificação hoje.")
        return

    for event in events:
        try:
            send_notification_for_event(event, dry_run=dry_run)
        except Exception as e:
            event_name = event.get('rule').get_event_type_display() if event.get('rule') else 'Desconhecido'
            emp_name = event.get('employee').name if event.get('employee') else 'Desconhecido'
            logger.error(f"Falha ao processar evento [{event_name}] para [{emp_name}]: {e!s}")

def send_notification_for_event(event: dict, dry_run: bool = False) -> None:
    """
    Tenta registrar o log atomicamente. Se conseguir, envia o e-mail.
    Se falhar por concorrência (IntegrityError), aborta em silêncio (já foi enviado).
    """
    rule = event['rule']
    employee = event['employee']
    # Avisos sobre funcionários desligados não fazem sentido, exceto quando o
    # próprio aviso é consequência do desligamento (ex.: plano de carreira
    # cancelado porque o funcionário saiu). Esses eventos marcam a flag abaixo.
    if employee.termination_date and not event.get('notify_terminated_employee'):
        logger.info(f"Ignorado: Notificação de [{event['rule'].get_event_type_display()}] abortada para {employee.name} (colaborador desligado em {employee.termination_date}).")
        return
    related_object = event['related_object']
    event_date = event['event_date']
    reference_year = event['reference_year']

    recipients_list = get_recipients_for_event(event)
    
    if not recipients_list:
        logger.info(f"Ignorado: Sem destinatários ativos para a regra [{rule.get_event_type_display()}].")
        return

    sorted_snapshot = sorted(recipients_list)

    content_type = ContentType.objects.get_for_model(related_object, for_concrete_model=True)
    object_id = related_object.pk

    event_name_display = rule.get_event_type_display()
    formatted_date = event_date.strftime("%d/%m/%Y")
    
    subject = event.get('custom_subject') or f"Aviso RH: {event_name_display} - {employee.name}"
    body = event.get('custom_body') or (
        f"Olá,\n\n"
        f"Este é um aviso automático do sistema de RH.\n\n"
        f"Evento: {event_name_display}\n"
        f"Colaborador: {employee.name}\n"
        f"Data da Ocorrência: {formatted_date}\n\n"
        f"Por favor, tome as providências necessárias."
    )

    if dry_run:
        already_sent = NotificationLog.objects.filter(
            rule=rule,
            content_type=content_type,
            object_id=object_id,
            reference_year=reference_year
        ).exists()

        if already_sent:
            logger.debug(f"[DRY-RUN] Já enviado anteriormente para [{employee.name}] - Ano {reference_year}, ignorado.")
        else:
            logger.info(f"[DRY-RUN] Simulação: Enviaria [{event_name_display}] para {len(sorted_snapshot)} e-mail(s): {sorted_snapshot}")
        
        return

    try:
        with transaction.atomic():
            NotificationLog.objects.create(
                rule=rule,
                employee=employee,
                content_type=content_type,
                object_id=object_id,
                reference_year=reference_year,
                recipients_snapshot=sorted_snapshot
            )
            
            send_mail(
                subject=subject,
                message=body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=sorted_snapshot,
                fail_silently=False, 
            )
            
    except IntegrityError:
        logger.debug(f"Idempotência: Outro processo já enviou/está enviando [{event_name_display}] para [{employee.name}] - Ano {reference_year}.")
        return

    except Exception:
        raise

    logger.info(f"Sucesso: Notificação de [{event_name_display}] enviada e registrada para {len(sorted_snapshot)} e-mail(s) sobre [{employee.name}].")


def notify_career_plan_event(plan: CareerPlan, event_type: str, dry_run: bool = False) -> None:
    """
    Constrói o dicionário padrão de evento e dispara o e-mail usando a infraestrutura existente.
    Fail-safe: Se a regra não existir, apenas loga e aborta.
    """
    rule = NotificationRule.objects.filter(event_type=event_type, is_active=True).first()
    
    if not rule:
        logger.warning(f"Sem regra ativa configurada para [{event_type}]. E-mail não enviado para {plan.employee.name}.")
        return
    
    subject = f"Aviso RH: {rule.get_event_type_display()} - {plan.employee.name}"
    body = (
        f"Olá,\n\n"
        f"Aviso do Módulo de Plano de Carreira:\n\n"
        f"Colaborador: {plan.employee.name}\n"
        f"Próximo Cargo: {plan.proposed_job.name}\n"
        f"Data da Promoção: {plan.promotion_date.strftime('%d/%m/%Y')}\n"
        f"Status Atualizado: {plan.get_status_display()}\n"
    )
    if plan.cancellation_reason:
        body += f"Motivo do Cancelamento: {plan.cancellation_reason}\n"
        
    body += "\nPor favor, acesse o sistema para mais detalhes."

    event_dict = {
        'event_type': event_type,
        'rule': rule,
        'employee': plan.employee,
        'related_object': plan,
        'event_date': plan.promotion_date,
        'reference_year': plan.promotion_date.year,
        'custom_subject': subject,
        'custom_body': body,
        # O cancelamento por desligamento precisa chegar ao RH mesmo com o
        # funcionário já desligado.
        'notify_terminated_employee': event_type == EventTypes.CAREER_PLAN_CANCELLED,
    }

    send_notification_for_event(event_dict, dry_run=dry_run)


def process_career_plans(dry_run: bool = False) -> None:
    """
    Motor diário de transições de status do Plano de Carreira.
    Roda via Hub (run_automations).
    """
    from rhcontrol.models import (
        EmployeeHistory,  # Importação local para garantir acesso ao histórico
    )

    today = timezone.localdate()
    if dry_run:
        logger.info(f"=== [DRY-RUN] Iniciando simulação de Planos de Carreira para {today} ===")
    else:
        logger.info(f"=== Iniciando processamento de Planos de Carreira para {today} ===")

    plans_to_cancel_dismissed = CareerPlan.objects.filter(
        status__in=[CareerPlan.PlanStatus.SCHEDULED, CareerPlan.PlanStatus.AWAITING_CONFIRMATION, CareerPlan.PlanStatus.CONFIRMED],
        employee__termination_date__isnull=False,
        employee__termination_date__lte=today
    )
    for plan in plans_to_cancel_dismissed:
        if dry_run:
            logger.info(f"[DRY-RUN] Cancelaria plano de [{plan.employee.name}] (Motivo: Funcionário desligado).")
        else:
            plan.status = CareerPlan.PlanStatus.CANCELLED
            plan.cancellation_reason = 'Funcionário desligado'
            plan.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
            notify_career_plan_event(plan, EventTypes.CAREER_PLAN_CANCELLED)

    scheduled_plans = CareerPlan.objects.filter(status=CareerPlan.PlanStatus.SCHEDULED)
    for plan in scheduled_plans:
        window_start = plan.promotion_date - timedelta(days=30)

        if today >= plan.promotion_date:
            if dry_run:
                logger.info(f"[DRY-RUN] Cancelaria plano de [{plan.employee.name}] (Motivo: Janela perdida/cron inativo).")
            else:
                plan.status = CareerPlan.PlanStatus.CANCELLED
                plan.cancellation_reason = 'Janela perdida/cron inativo'
                plan.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
                notify_career_plan_event(plan, EventTypes.CAREER_PLAN_CANCELLED)

        elif today >= window_start and plan.reminder_sent_at is None:
            if dry_run:
                logger.info(f"[DRY-RUN] Mudaria status de [{plan.employee.name}] para AWAITING_CONFIRMATION e enviaria aviso.")
            else:
                plan.status = CareerPlan.PlanStatus.AWAITING_CONFIRMATION
                plan.reminder_sent_at = timezone.now()
                plan.save(update_fields=['status', 'reminder_sent_at', 'updated_at'])
                notify_career_plan_event(plan, EventTypes.CAREER_PLAN_REMINDER)

    expired_plans = CareerPlan.objects.filter(
        status=CareerPlan.PlanStatus.AWAITING_CONFIRMATION,
        promotion_date__lte=today
    )
    for plan in expired_plans:
        if dry_run:
            logger.info(f"[DRY-RUN] Cancelaria plano de [{plan.employee.name}] (Motivo: Prazo expirado sem confirmação do RH).")
        else:
            plan.status = CareerPlan.PlanStatus.CANCELLED
            plan.cancellation_reason = 'Prazo de confirmação expirado'
            plan.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
            notify_career_plan_event(plan, EventTypes.CAREER_PLAN_CANCELLED)

    due_today_plans = CareerPlan.objects.filter(
        status=CareerPlan.PlanStatus.CONFIRMED,
        promotion_date__lte=today,
        effective_applied_at__isnull=True
    )
    for plan in due_today_plans:
        employee = plan.employee

        if plan.proposed_job.department != employee.department:
            if dry_run:
                logger.info(f"[DRY-RUN] Cancelaria plano de [{employee.name}] (Conflito: Setor alterado manualmente).")
            else:
                plan.status = CareerPlan.PlanStatus.CANCELLED
                plan.cancellation_reason = 'Conflito: Setor alterado manualmente antes da promoção'
                plan.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
                notify_career_plan_event(plan, EventTypes.CAREER_PLAN_CANCELLED)
            continue
            
        if dry_run:
            logger.info(f"[DRY-RUN] Efetivaria promoção de [{employee.name}] para o cargo [{plan.proposed_job.name}]. Salvaria histórico.")
        else:
            try:
                # 1. Guarda os valores antigos antes de atualizar o funcionário
                old_job_title = str(employee.job_title) if employee.job_title else None
                old_salary = employee.current_salary

                with transaction.atomic():
                    # 2. Atualiza os dados do funcionário
                    employee.job_title = plan.proposed_job
                    employee.department = plan.proposed_job.department
                    employee.current_salary = plan.proposed_salary
                    # Correção bônus: Adicionado 'department' no update_fields para não dar erro
                    employee.save(update_fields=['job_title', 'department', 'current_salary']) 
                    
                    # 3. Atualiza os dados do plano
                    plan.status = CareerPlan.PlanStatus.EFFECTIVE
                    plan.effective_applied_at = timezone.now()
                    plan.save(update_fields=['status', 'effective_applied_at', 'updated_at'])

                    # 4. REGISTRA O HISTÓRICO PARA APARECER NO PAINEL DO FUNCIONÁRIO
                    EmployeeHistory.objects.create(
                        employee=employee,
                        date_changed=today,
                        old_job_title=old_job_title,
                        new_job_title=str(plan.proposed_job),
                        old_salary=old_salary,
                        new_salary=plan.proposed_salary,
                        reason="Plano de Carreira"
                    )

                notify_career_plan_event(plan, EventTypes.CAREER_PLAN_EFFECTIVE)
                logger.info(f"Promoção de [{employee.name}] efetivada com sucesso e histórico registrado.")
            except Exception as e:
                logger.error(f"Falha crítica ao efetivar promoção do plano {plan.id}: {e!s}")

    if dry_run:
        logger.info("=== [DRY-RUN] Finalizado ===")


# ═══════════════════════════════════════════════════════════════════════════════
#
#  UPCOMING EVENTS ENGINE
#  ──────────────────────
#  Centralized service that aggregates "upcoming events" across all HR models
#  for use in the dashboard card, filtered events page, and future analytics.
#
#  HOW TO ADD A NEW CATEGORY
#  ─────────────────────────
#  1. Choose a category name string (e.g. "MEDICAL_EXAM_DUE").
#  2. Write a private generator:
#         def _ue_generate_<category>(start, end, filters) -> list[dict]
#     Use _ue_append() to build each dict, _ue_in_range() to test dates.
#  3. Register it in _UE_GENERATORS at the bottom of this section.
#  4. Done — get_upcoming_events() calls all registered generators automatically.
#
# ═══════════════════════════════════════════════════════════════════════════════


_UE_MAX_RANGE    = 180
_UE_DEFAULT_DAYS = 30
_UE_MAX_LIMIT    = 500
_UE_REMINDER_DAYS = 30   # days before promotion_date to generate CAREER_PLAN_REMINDER_WINDOW

_UE_ACTIVE_CAREER_STATUSES = {
    CareerPlan.PlanStatus.SCHEDULED,
    CareerPlan.PlanStatus.AWAITING_CONFIRMATION,
    CareerPlan.PlanStatus.CONFIRMED,
    CareerPlan.PlanStatus.EFFECTIVE,
    CareerPlan.PlanStatus.CANCELLED,
}

# ── Category metadata: icon / pill CSS class / human label ─────
# Add one entry here whenever you register a new category.

_UE_CATEGORY_META: dict[str, dict] = {
    "BIRTHDAY":                      {"icon": "fa-birthday-cake",        "pill_class": "birthday",                      "category_label": "Aniversário"},
    "COMPANY_ANNIVERSARY":           {"icon": "fa-building",             "pill_class": "company_anniversary",           "category_label": "Aniversário de Empresa"},
    "VACATION_START":                {"icon": "fa-umbrella-beach",       "pill_class": "vacation_start",                "category_label": "Início de Férias"},
    "VACATION_RETURN":               {"icon": "fa-plane-arrival",        "pill_class": "vacation_return",               "category_label": "Retorno de Férias"},
    "TRAINING_DATE":                 {"icon": "fa-chalkboard-teacher",   "pill_class": "training_date",                 "category_label": "Treinamento"},
    "CAREER_PLAN_PROMOTION_DATE":    {"icon": "fa-chart-line",           "pill_class": "career_plan_promotion_date",    "category_label": "Promoção"},
    "CAREER_PLAN_REMINDER_WINDOW":   {"icon": "fa-chart-line",           "pill_class": "career_plan_reminder_window",   "category_label": "Aviso de Promoção (30d)"},
    "TRIAL_60_WARNING":              {"icon": "fa-exclamation-triangle",  "pill_class": "trial_60_warning",              "category_label": "Contrato (60 dias)"},
    "TRIAL_90_WARNING":              {"icon": "fa-exclamation-triangle",  "pill_class": "trial_90_warning",              "category_label": "Contrato (90 dias)"},
}
_UE_META_FALLBACK = {"icon": "fa-calendar", "pill_class": "default", "category_label": "Evento"}


# ── Low-level helpers ───────────────────────────────────────────

def _ue_clamp(start: date | None, end: date | None) -> tuple[date, date]:
    """Enforce default and maximum date range."""
    today = timezone.localdate()
    if start is None:
        start = today
    if end is None:
        end = start + timedelta(days=_UE_DEFAULT_DAYS)
    if (end - start).days > _UE_MAX_RANGE:
        end = start + timedelta(days=_UE_MAX_RANGE)
    return start, end


def _ue_in_range(d: date, start: date, end: date) -> bool:
    return start <= d <= end


def _ue_append(
    events: list,
    *,
    date:            date,
    category:        str,
    title:           str,
    object_type:     str,
    object_id:       int,
    status:          str           = "PENDING",
    employee_id:     int | None = None,
    employee_name:   str | None = None,
    department_name: str | None = None,
    email_event:     bool           = False,
    requires_action: bool           = False,
) -> None:
    meta = _UE_CATEGORY_META.get(category, _UE_META_FALLBACK)
    events.append({
        "date":            date,
        "category":        category,
        "title":           title,
        "employee_id":     employee_id,
        "employee_name":   employee_name,
        "department_name": department_name,
        "object_type":     object_type,
        "object_id":       object_id,
        "status":          status,
        "email_event":     email_event,
        "requires_action": requires_action,
        # ── Template helpers (Fix C) ──────────────────────────
        "icon":            meta["icon"],
        "pill_class":      meta["pill_class"],
        "category_label":  meta["category_label"],
    })


def _ue_next_annual(ref: date, start: date, end: date) -> date | None:
    """
    Return the next occurrence of a recurring annual date (birthday, anniversary)
    that falls within [start, end]. Handles Feb-29 gracefully.
    """
    m, d = ref.month, ref.day
    for year in range(start.year, end.year + 1):
        safe_d = min(d, _calendar.monthrange(year, m)[1])
        try:
            occ = date(year, m, safe_d)
        except ValueError:
            continue
        if _ue_in_range(occ, start, end):
            return occ
    return None


# ── Event generators ────────────────────────────────────────────

def _ue_generate_birthday(start: date, end: date, filters: dict) -> list[dict]:
    events: list[dict] = []
    qs = Employee.objects.select_related("department").filter(
        termination_date__isnull=True, birth_date__isnull=False
    )
    if filters.get("employee_id"):
        qs = qs.filter(pk=filters["employee_id"])
    if filters.get("department_id"):
        qs = qs.filter(department_id=filters["department_id"])

    for emp in qs:
        occ = _ue_next_annual(emp.birth_date, start, end)
        if occ is None:
            continue
        age = occ.year - emp.birth_date.year
        _ue_append(
            events,
            date=occ, category="BIRTHDAY",
            title=f"Aniversário de {emp.name} ({age} anos)",
            object_type="employee", object_id=emp.pk,
            employee_id=emp.pk, employee_name=emp.name,
            department_name=emp.department.name if emp.department_id else None,
            email_event=True,
        )
    return events


def _ue_generate_company_anniversary(start: date, end: date, filters: dict) -> list[dict]:
    events: list[dict] = []
    qs = Employee.objects.select_related("department").filter(
        termination_date__isnull=True, hire_date__isnull=False
    )
    if filters.get("employee_id"):
        qs = qs.filter(pk=filters["employee_id"])
    if filters.get("department_id"):
        qs = qs.filter(department_id=filters["department_id"])

    for emp in qs:
        occ = _ue_next_annual(emp.hire_date, start, end)
        if occ is None:
            continue
        years = occ.year - emp.hire_date.year
        _ue_append(
            events,
            date=occ, category="COMPANY_ANNIVERSARY",
            title=f"{emp.name} — {years} ano{'s' if years != 1 else ''} de empresa",
            object_type="employee", object_id=emp.pk,
            employee_id=emp.pk, employee_name=emp.name,
            department_name=emp.department.name if emp.department_id else None,
            email_event=True,
        )
    return events


def _ue_generate_vacations(start: date, end: date, filters: dict) -> list[dict]:
    events: list[dict] = []

    # Two separate queries then deduplicated via distinct() on union
    qs = (
        Vacation.objects.select_related("employee", "employee__department")
        .filter(start_date__range=(start, end))
        | Vacation.objects.select_related("employee", "employee__department")
        .filter(return_date__range=(start, end))
    ).distinct()

    if filters.get("employee_id"):
        qs = qs.filter(employee_id=filters["employee_id"])
    if filters.get("department_id"):
        qs = qs.filter(employee__department_id=filters["department_id"])

    for vac in qs:
        emp  = vac.employee
        dept = emp.department.name if emp.department_id else None

        if vac.start_date and _ue_in_range(vac.start_date, start, end):
            _ue_append(
                events,
                date=vac.start_date, category="VACATION_START",
                title=f"Início de férias — {emp.name}",
                object_type="vacation", object_id=vac.pk,
                employee_id=emp.pk, employee_name=emp.name, department_name=dept,
            )

        if vac.return_date and _ue_in_range(vac.return_date, start, end):
            _ue_append(
                events,
                date=vac.return_date, category="VACATION_RETURN",
                title=f"Retorno de férias — {emp.name}",
                object_type="vacation", object_id=vac.pk,
                employee_id=emp.pk, employee_name=emp.name, department_name=dept,
            )
    return events


def _ue_generate_trainings(start: date, end: date, filters: dict) -> list[dict]:
    events: list[dict] = []
    # Integração fica de fora: a data dela é só registro, não um evento a avisar.
    qs = Training.objects.filter(start_date__range=(start, end), is_integration=False)

    if filters.get("department_id"):
        qs = qs.filter(target_department_id=filters["department_id"])
    if filters.get("employee_id"):
        qs = qs.filter(scheduled_employees__pk=filters["employee_id"])

    for t in qs:
        _ue_append(
            events,
            date=t.start_date, category="TRAINING_DATE",
            title=f"Treinamento: {t.training_name}",
            object_type="training", object_id=t.pk,
            department_name=t.target_department.name if t.target_department_id else None,
            email_event=True,
        )
    return events


def _ue_generate_career_plans(start: date, end: date, filters: dict) -> list[dict]:
    events: list[dict] = []

    # ── Promotion date events ─────────────────────────────────────
    promo_qs = (
        CareerPlan.objects
        .select_related("employee", "employee__department", "proposed_job")
        .filter(promotion_date__range=(start, end), status__in=_UE_ACTIVE_CAREER_STATUSES)
    )

    # ── Reminder window: (promotion_date - 30d) falls in [start, end]
    #    ⟹  promotion_date ∈ [start+30, end+30]
    r_start = start + timedelta(days=_UE_REMINDER_DAYS)
    r_end   = end   + timedelta(days=_UE_REMINDER_DAYS)
    reminder_qs = (
        CareerPlan.objects
        .select_related("employee", "employee__department", "proposed_job")
        .filter(
            promotion_date__range=(r_start, r_end),
            status__in={
                CareerPlan.PlanStatus.SCHEDULED,
                CareerPlan.PlanStatus.AWAITING_CONFIRMATION,
                CareerPlan.PlanStatus.CONFIRMED,
            },
        )
    )

    for kind, qs in (("promotion", promo_qs), ("reminder", reminder_qs)):
        if filters.get("employee_id"):
            qs = qs.filter(employee_id=filters["employee_id"])
        if filters.get("department_id"):
            qs = qs.filter(employee__department_id=filters["department_id"])
        if filters.get("status"):
            qs = qs.filter(status=filters["status"])

        # Comparar pelo rótulo, e não com "qs is promo_qs": cada .filter()
        # acima cria um queryset novo, e com filtro de funcionário/setor a
        # identidade se perdia e as promoções caíam no ramo de aviso.
        if kind == "promotion":
            for plan in qs:
                emp  = plan.employee
                dept = emp.department.name if emp.department_id else None
                _ue_append(
                    events,
                    date=plan.promotion_date, category="CAREER_PLAN_PROMOTION_DATE",
                    title=f"Promoção de {emp.name} → {plan.proposed_job.name} ({plan.get_status_display()})",
                    object_type="careerplan", object_id=plan.pk,
                    status=plan.status,
                    employee_id=emp.pk, employee_name=emp.name, department_name=dept,
                    email_event=True,
                    requires_action=(plan.status == CareerPlan.PlanStatus.AWAITING_CONFIRMATION),
                )
        else:
            for plan in qs:
                emp  = plan.employee
                dept = emp.department.name if emp.department_id else None
                reminder_date = plan.promotion_date - timedelta(days=_UE_REMINDER_DAYS)
                if not _ue_in_range(reminder_date, start, end):
                    continue
                _ue_append(
                    events,
                    date=reminder_date, category="CAREER_PLAN_REMINDER_WINDOW",
                    title=f"Aviso: promoção de {emp.name} em {plan.promotion_date.strftime('%d/%m/%Y')} (30 dias)",
                    object_type="careerplan", object_id=plan.pk,
                    status=plan.status,
                    employee_id=emp.pk, employee_name=emp.name, department_name=dept,
                    email_event=True, requires_action=True,
                )
    return events

def _ue_generate_contract_end(start: date, end: date, filters: dict) -> list[dict]:
    from datetime import timedelta
    events: list[dict] = []
    WARNING_OFFSET = 15 
    
    qs = Employee.objects.select_related("department").filter(
        contract_end_date__isnull=False,
        termination_date__isnull=True,
    )
    
    if filters.get("employee_id"):
        qs = qs.filter(pk=filters["employee_id"])
    if filters.get("department_id"):
        qs = qs.filter(department_id=filters["department_id"])

    for emp in qs:
        warning_date = emp.contract_end_date - timedelta(days=WARNING_OFFSET)
        
        if not _ue_in_range(warning_date, start, end):
            continue
            
        _ue_append(
            events,
            date=emp.contract_end_date, # CORREÇÃO: Data real do fim do contrato em negrito!
            category="CONTRACT_END_WARNING",
            title=f"Fim de Contrato (Prazo Determinado) — {emp.name}",
            object_type="employee", object_id=emp.pk,
            employee_id=emp.pk, employee_name=emp.name,
            department_name=emp.department.name if emp.department_id else None,
            email_event=True, requires_action=True,
        )
    return events

def _ue_generate_trial(start: date, end: date, filters: dict) -> list[dict]:
    from datetime import timedelta
    events: list[dict] = []
    WARNING_OFFSET = 5

    milestones = [
        (60, "TRIAL_60_WARNING",  "Aviso (60 dias): Experiência de {name} encerra dia {data_fim}"),
        (90, "TRIAL_90_WARNING",  "Aviso (90 dias): Experiência de {name} encerra dia {data_fim}"),
    ]

    for days, category, title_tpl in milestones:
        qs = Employee.objects.select_related("department").filter(
            is_trial_contract=True,
            termination_date__isnull=True,
        )
        
        if filters.get("employee_id"):
            qs = qs.filter(pk=filters["employee_id"])
        if filters.get("department_id"):
            qs = qs.filter(department_id=filters["department_id"])

        for emp in qs:
            if not emp.hire_date:
                continue
                
            contract_end = emp.hire_date + timedelta(days=(days - 1))
            warning_date = contract_end - timedelta(days=WARNING_OFFSET)
            
            # O filtro CONTINUA usando a data de aviso (para o Cron e Dashboard acharem no dia certo)
            if not _ue_in_range(warning_date, start, end):
                continue
            
            formatted_end_date = contract_end.strftime('%d/%m/%Y')
                
            _ue_append(
                events,
                date=contract_end, # CORREÇÃO: Passamos a data real para o HTML imprimir em negrito!
                category=category,
                title=title_tpl.format(name=emp.name, data_fim=formatted_end_date),
                object_type="employee", object_id=emp.pk,
                employee_id=emp.pk, employee_name=emp.name,
                department_name=emp.department.name if emp.department_id else None,
                email_event=True, requires_action=True,
            )
    return events


# ── Generator registry ──────────────────────────────────────────
# Maps frozenset(categories_produced) → generator_function.
# Add new generators here — no other code changes needed.

_UE_GENERATORS = {
    frozenset({"BIRTHDAY"}):                              _ue_generate_birthday,
    frozenset({"COMPANY_ANNIVERSARY"}):                   _ue_generate_company_anniversary,
    frozenset({"VACATION_START", "VACATION_RETURN"}):     _ue_generate_vacations,
    frozenset({"TRAINING_DATE"}):                         _ue_generate_trainings,
    frozenset({
        "CAREER_PLAN_PROMOTION_DATE",
        "CAREER_PLAN_REMINDER_WINDOW",
    }):                                                   _ue_generate_career_plans,
    frozenset({"TRIAL_60_WARNING", "TRIAL_90_WARNING"}):  _ue_generate_trial,
    frozenset({"CONTRACT_END_WARNING"}):                  _ue_generate_contract_end,
}


# ── Public API ──────────────────────────────────────────────────

def get_upcoming_events(
    start_date:        date | None = None,
    end_date:          date | None = None,
    categories:        list[str] | None = None,
    only_email_events: bool = False,
    employee_id:       int | None = None,
    department_id:     int | None = None,
    status:            str | None = None,
    limit:             int = 200,
) -> list[dict]:
    """
    Return a sorted list of upcoming HR event dicts.

    Parameters
    ----------
    start_date        : Range start (defaults to today).
    end_date          : Range end (defaults to start + 30 days; max 180 days).
    categories        : Whitelist of category strings. None = all categories.
    only_email_events : Return only events where email_event=True.
    employee_id       : Filter to a single employee.
    department_id     : Filter to a single department.
    status            : Filter career plan events by status value.
    limit             : Max results (hard cap: 500).

    Returns
    -------
    list[dict] sorted by (date, category), each dict has:
        date, category, title, employee_id, employee_name,
        department_name, object_type, object_id, status,
        email_event, requires_action
    """
    start, end = _ue_clamp(start_date, end_date)
    limit = min(limit, _UE_MAX_LIMIT)

    filters = {
        "employee_id":   employee_id,
        "department_id": department_id,
        "status":        status,
    }

    requested = set(categories) if categories else None
    events: list[dict] = []

    for category_set, generator_fn in _UE_GENERATORS.items():
        if requested is not None and category_set.isdisjoint(requested):
            continue
        events.extend(generator_fn(start, end, filters))

    # Post-generation filters
    if requested:
        events = [e for e in events if e["category"] in requested]
    if only_email_events:
        events = [e for e in events if e["email_event"]]

    events.sort(key=lambda e: (e["date"], e["category"]))
    return events[:limit]

def get_historical_minimum_wage(year: int) -> float:
    """
    Retorna o valor do salário mínimo brasileiro para o ano solicitado.
    Baseado no histórico oficial.
    """
    MIN_WAGE_HISTORY = {
        1998: 130.00, 1999: 136.00, 2000: 151.00,
        2001: 180.00, 2002: 200.00, 2003: 240.00,
        2004: 260.00, 2005: 300.00, 2006: 350.00,
        2007: 380.00, 2008: 415.00, 2009: 465.00,
        2010: 510.00, 2011: 540.00, 2012: 622.00,
        2013: 678.00, 2014: 724.00, 2015: 788.00,
        2016: 880.00, 2017: 937.00, 2018: 954.00,
        2019: 998.00, 2020: 1045.00, 2021: 1100.00,
        2022: 1212.00, 2023: 1320.00,2024: 1412.00,
        2025: 1518.00, 2026: 1621.00,
    }

    return MIN_WAGE_HISTORY.get(year, 1621.00)


def get_training_attendance_ranking(today: date | None = None) -> list[dict]:
    """
    Tempo (em minutos) e presença em treinamentos de cada funcionário ativo.

    - Conta só os treinamentos que já começaram (ou sem data); Fundamentais e
      de Integração ficam de fora porque a presença neles é automática.
    - "Podia participar" vem do cadastro de cada treinamento (Previstos); quem
      consta como presente também conta como previsto.
    - Ordem: mais tempo, maior % de presença, nome. Quem não foi previsto em
      nenhum treinamento aparece com 0/0 e sem %.
    """
    today = today or timezone.localdate()
    trainings = (
        Training.objects.filter(is_fundamental=False, is_integration=False)
        .filter(Q(start_date__isnull=True) | Q(start_date__lte=today))
        .prefetch_related("scheduled_employees", "attended_employees")
    )

    scheduled_by_employee: dict[int, set[int]] = {}
    attended_by_employee: dict[int, set[int]] = {}
    minutes_by_training: dict[int, int] = {}
    for training in trainings:
        minutes_by_training[training.pk] = training.training_total_minutes
        attended_ids = {e.pk for e in training.attended_employees.all()}
        for employee_id in {e.pk for e in training.scheduled_employees.all()} | attended_ids:
            scheduled_by_employee.setdefault(employee_id, set()).add(training.pk)
        for employee_id in attended_ids:
            attended_by_employee.setdefault(employee_id, set()).add(training.pk)

    ranking = []
    employees = Employee.objects.filter(termination_date__isnull=True).select_related("department")
    for employee in employees:
        scheduled = len(scheduled_by_employee.get(employee.pk, ()))
        attended = attended_by_employee.get(employee.pk, set())
        minutes = sum(minutes_by_training[pk] for pk in attended)
        ranking.append({
            "employee": employee,
            "minutes": minutes,
            "duration": format_minutes(minutes),
            "attended": len(attended),
            "scheduled": scheduled,
            "rate": round(len(attended) * 100 / scheduled) if scheduled else None,
        })

    ranking.sort(key=lambda row: (-row["minutes"], -(row["rate"] or 0), row["employee"].name))
    return ranking
